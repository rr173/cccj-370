class _ChargingPlanner:
    """Chronological energy + charger placement search for one assignment.

    Steps are processed in global chronological order (each vehicle's gaps and
    trips are already ordered).  At a step the DFS knows that vehicle's
    current battery level, so it only enumerates *critical* session lengths:

    * ``0`` — leave the gap empty (legal when the current trip is covered);
    * the exact deficit needed to cover the current trip (compact minimum);
    * the buffer needed so the battery after this session covers the current
      trip *and every later trip of the same vehicle* even with no further
      charging (forces early over-charging around blocked/contended gaps).

    For each critical length it enumerates every integer placement inside the
    charger's currently free runs, backtracking jointly across vehicles and
    chargers while the shared occupancy list enforces one session per charger
    and all downtime/external windows.  An energy-only lookahead prunes states
    that cannot cover the remaining trips even with maximal future charging.
    The first complete solution is returned; shortest lengths are tried first
    so the emitted plan uses near-minimal charging minutes and leaves the most
    charger room for other plans.
    """

    TIME_LIMIT_SECONDS = 10.0

    def __init__(
        self,
        tasks: List[Tuple[Vehicle, List[str]]],
        charger_ids: List[str],
        blocks: List[ChargerBlock],
        external_busy: List[Dict[str, Any]],
        trip_info: Dict[str, Tuple[int, int, Dict[str, str]]],
        trip_energies: Dict[str, int],
    ) -> None:
        self.tasks = tasks
        self.charger_ids = charger_ids
        self.trip_info = trip_info
        self.trip_energies = trip_energies
        self.deadline = time.monotonic() + self.TIME_LIMIT_SECONDS
        self.busy: Dict[str, List[Tuple[int, int]]] = {
            charger_id: [] for charger_id in charger_ids
        }
        for item in external_busy:
            if item["charger_id"] in self.busy:
                self.busy[item["charger_id"]].append(
                    (item["start_minute"], item["end_minute"])
                )
        for block in blocks:
            if block.charger_id in self.busy:
                self.busy[block.charger_id].append(
                    (block.start_minute, block.end_minute)
                )
        for intervals in self.busy.values():
            intervals.sort()

        self.steps: List[Dict[str, Any]] = []
        self.initial_energy: Dict[str, int] = {}
        self.remaining_draw_at: List[int] = []
        for vehicle, trips in tasks:
            self.initial_energy[vehicle.id] = vehicle.midnight_charge
            previous_return = DAY_START
            vehicle_draw_total = sum(trip_energies[tid] for tid in trips)
            consumed = 0
            for index, trip_id in enumerate(trips):
                departure = trip_info[trip_id][0]
                gap_start = previous_return if index > 0 else DAY_START
                self.steps.append(
                    {
                        "vehicle": vehicle,
                        "vehicle_id": vehicle.id,
                        "trip_id": trip_id,
                        "gap_start": gap_start,
                        "gap_end": departure,
                    }
                )
                # Draw of this trip plus all later trips of the vehicle.
                self.remaining_draw_at.append(
                    vehicle_draw_total - consumed
                )
                consumed += trip_energies[trip_id]
                previous_return = trip_info[trip_id][1]

        self.chosen: List[Optional[_Window]] = [None] * len(self.steps)

    # ------------------------------------------------------------------
    def run(self) -> Optional[Dict[str, List[_Window]]]:
        energy = dict(self.initial_energy)
        if not self._dfs(0, energy):
            return None
        result: Dict[str, List[_Window]] = {
            vehicle.id: [] for vehicle, _ in self.tasks
        }
        for index, window in enumerate(self.chosen):
            if window is not None:
                result[self.steps[index]["vehicle_id"]].append(window)
        for sessions in result.values():
            sessions.sort(key=lambda w: (w.start, w.charger_id))
        return result

    # ------------------------------------------------------------------
    def _dfs(self, index: int, energy: Dict[str, int]) -> bool:
        if index == len(self.steps):
            return True
        if time.monotonic() > self.deadline:
            raise ValidationError(
                "fleet scheduling search exceeded its time budget"
            )
        step = self.steps[index]
        vehicle: Vehicle = step["vehicle"]
        vid = vehicle.id
        trip_id = step["trip_id"]
        need = self.trip_energies[trip_id]
        charge = energy[vid]
        gap_start, gap_end = step["gap_start"], step["gap_end"]
        gap_len = max(0, gap_end - gap_start)
        headroom = max(0, vehicle.battery_cap - charge)

        def advance(level_after_charge: int) -> Optional[Dict[str, int]]:
            if level_after_charge < need:
                return None
            nxt = dict(energy)
            nxt[vid] = level_after_charge - need
            return nxt

        # Critical lengths for this gap.
        lengths = {0}
        deficit = max(0, need - charge)
        if deficit > 0:
            lengths.add(min(deficit, gap_len, headroom))
        buffer_need = max(0, self.remaining_draw_at[index] - charge)
        if buffer_need > 0:
            lengths.add(min(buffer_need, gap_len, headroom))
        positive_lengths = sorted(length for length in lengths if length > 0)

        candidates = self._candidate_windows(index, positive_lengths)
        for window, length in candidates:
            self.busy[window.charger_id].append((window.start, window.end))
            self.busy[window.charger_id].sort()
            self.chosen[index] = window
            level_after = min(vehicle.battery_cap, charge + length)
            nxt = advance(level_after)
            if (
                nxt is not None
                and self._energy_lookahead(index + 1, nxt)
                and self._dfs(index + 1, nxt)
            ):
                return True
            self.chosen[index] = None
            self.busy[window.charger_id].remove((window.start, window.end))

        # Empty gap.
        nxt = advance(charge)
        if (
            nxt is not None
            and self._energy_lookahead(index + 1, nxt)
            and self._dfs(index + 1, nxt)
        ):
            return True
        return False

    def _energy_lookahead(
        self, start_index: int, energy: Dict[str, int]
    ) -> bool:
        """Necessary energy-only check over later steps (charger ignored)."""

        levels = dict(energy)
        for index in range(start_index, len(self.steps)):
            step = self.steps[index]
            vehicle = step["vehicle"]
            vid = vehicle.id
            level = levels[vid]
            gap_capacity = max(0, step["gap_end"] - step["gap_start"])
            level = min(vehicle.battery_cap, level + gap_capacity)
            need = self.trip_energies[step["trip_id"]]
            if level < need:
                return False
            levels[vid] = level - need
        return True

    def _candidate_windows(
        self, step_index: int, lengths: List[int]
    ) -> List[Tuple[_Window, int]]:
        if not lengths or not self.charger_ids:
            return []
        step = self.steps[step_index]
        gap_start, gap_end = step["gap_start"], step["gap_end"]
        seen: set = set()
        candidates: List[Tuple[_Window, int]] = []
        for charger_id in self.charger_ids:
            for run_start, run_end in self._free_runs(
                charger_id, gap_start, gap_end
            ):
                run_length = run_end - run_start
                for length in lengths:
                    if length > run_length:
                        continue
                    for start in range(run_start, run_end - length + 1):
                        key = (charger_id, start, start + length)
                        if key in seen:
                            continue
                        seen.add(key)
                        candidates.append(
                            (_Window(charger_id, start, start + length), length)
                        )
        # Shortest sessions first -> minimum charging minutes on the first
        # complete solution; ties by placement then charger id.
        candidates.sort(
            key=lambda pair: (
                pair[1],
                pair[0].start,
                pair[0].charger_id,
                pair[0].end,
            )
        )
        return candidates

    def _free_runs(
        self, charger_id: str, gap_start: int, gap_end: int
    ) -> List[Tuple[int, int]]:
        runs: List[Tuple[int, int]] = []
        cursor = gap_start
        for start, end in self.busy[charger_id]:
            if end <= cursor:
                continue
            if start >= gap_end:
                break
            if start > cursor:
                runs.append((cursor, min(start, gap_end)))
            cursor = max(cursor, end)
            if cursor >= gap_end:
                break
        if cursor < gap_end:
            runs.append((cursor, gap_end))
        return runs
