    def _schedule_charging(
        self, assignment: Dict[str, str]
    ) -> Optional[_Solution]:
        # Group trips per vehicle and order them by departure minute.
        per_vehicle: Dict[str, List[str]] = {}
        for trip_id, vehicle_id in assignment.items():
            per_vehicle.setdefault(vehicle_id, []).append(trip_id)
        for trips in per_vehicle.values():
            trips.sort(key=lambda tid: self.trip_info[tid][0])

        tasks: List[Tuple[Vehicle, List[str]]] = [
            (self.vehicles[vid], per_vehicle[vid]) for vid in sorted(per_vehicle)
        ]
        planner = _ChargingPlanner(
            tasks=tasks,
            charger_ids=self.charger_ids,
            blocks=self.blocks,
            external_busy=self.charger_busy,
            trip_info=self.trip_info,
            trip_energies=self.trip_energies,
        )
        windows = planner.run()
        if windows is None:
            return None
        return _Solution(assignment=assignment, charging=windows)


class _ChargingPlanner:
    """Energy dynamic programming per vehicle + joint charger placement.

    Each vehicle's day is a sequence of gaps (before its first trip and
    between adjacent trips); a gap holds at most one continuous charging
    session.  The battery level is an integer bounded by ``battery_cap``, so a
    forward DP over reachable levels finds a minimum-total-charging trajectory
    and records the *critical* session lengths that occur on a cheapest
    trajectory (the exact deficit at each gap plus the DP transition length).
    The joint placement phase then assigns a charger and an integer start
    minute to every session with an MRV backtrack over free runs, enforcing
    one charger per session and all downtime/external windows.  Enumerating
    only critical lengths keeps the search bounded while remaining complete:
    any feasible energy chain can be represented by the deficit lengths the DP
    proves necessary plus the cheapest over-charging transitions.
    """

    # Per-plan wall-clock guard against pathological inputs; the supported
    # bounds (6 vehicles, 12 trips, 1440 minutes) make the real search far
    # smaller, this only prevents an unexpected combinatorial tail.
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
        # Shared charger occupancy: downtime windows plus other plans'
        # sessions are immutable; sessions placed here are added/removed.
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
        for vehicle, trips in tasks:
            previous_return = DAY_START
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
                previous_return = trip_info[trip_id][1]
        # Per step: sorted set of critical charging lengths (0 = skip).
        self.length_options: List[List[int]] = [[] for _ in self.steps]
        # Placement state, parallel to self.steps.
        self.placed: List[Optional[_Window]] = [None] * len(self.steps)

    # ------------------------------------------------------------------
    def run(self) -> Optional[Dict[str, List[_Window]]]:
        if not self._build_energy_options():
            return None
        if not self._place_sessions():
            return None
        result: Dict[str, List[_Window]] = {
            vehicle.id: [] for vehicle, _ in self.tasks
        }
        for index, window in enumerate(self.placed):
            if window is not None:
                result[self.steps[index]["vehicle_id"]].append(window)
        for sessions in result.values():
            sessions.sort(key=lambda w: (w.start, w.charger_id))
        return result

    # ------------------------------------------------------------------
    # Phase 1: per-vehicle energy DP -> critical session lengths
    # ------------------------------------------------------------------
    def _build_energy_options(self) -> bool:
        per_vehicle_steps: Dict[str, List[int]] = {}
        for index, step in enumerate(self.steps):
            per_vehicle_steps.setdefault(step["vehicle_id"], []).append(index)
        for vehicle, _trips in self.tasks:
            if not self._dp_vehicle(vehicle, per_vehicle_steps[vehicle.id]):
                return False
        return True

    def _dp_vehicle(self, vehicle: Vehicle, indices: List[int]) -> bool:
        """Minimize total charging minutes over one vehicle's gaps.

        ``dp[level]`` is the minimum charge minutes used after processing the
        current trip (energy already consumed).  Parent tables record the
        ``(pre-charge level, session length)`` transition per step so one
        cheapest trajectory can be reconstructed.
        """

        cap = vehicle.battery_cap
        dp: Dict[int, int] = {vehicle.midnight_charge: 0}
        tables: List[Dict[int, Tuple[int, int]]] = []
        for step_index in indices:
            step = self.steps[step_index]
            gap_len = step["gap_end"] - step["gap_start"]
            need = self.trip_energies[step["trip_id"]]
            next_cost: Dict[int, int] = {}
            parent: Dict[int, Tuple[int, int]] = {}
            for level, cost in dp.items():
                max_charge = min(gap_len, cap - level)
                for length in range(0, max_charge + 1):
                    charged = min(cap, level + length)
                    after_trip = charged - need
                    if after_trip < 0:
                        continue
                    new_cost = cost + length
                    if (
                        after_trip not in next_cost
                        or new_cost < next_cost[after_trip]
                    ):
                        next_cost[after_trip] = new_cost
                        parent[after_trip] = (level, length)
            if not next_cost:
                return False
            tables.append(parent)
            dp = next_cost

        # Cheapest final state; ties prefer the higher remaining charge.
        final_level = min(dp, key=lambda lv: (dp[lv], -lv))
        chosen_length: Dict[int, int] = {}
        level = final_level
        for pos in range(len(indices) - 1, -1, -1):
            pre_level, length = tables[pos][level]
            chosen_length[indices[pos]] = length
            level = pre_level

        for pos, step_index in enumerate(indices):
            step = self.steps[step_index]
            charge_at_gap_start = self._level_at_gap_start(
                vehicle, indices, pos, chosen_length
            )
            need = self.trip_energies[step["trip_id"]]
            deficit = max(0, need - charge_at_gap_start)
            gap_len = step["gap_end"] - step["gap_start"]
            headroom = cap - charge_at_gap_start
            options = {0, chosen_length[step_index]}
            if deficit > 0:
                options.add(min(deficit, gap_len, headroom))
            self.length_options[step_index] = sorted(
                length
                for length in options
                if 0 <= length <= gap_len and length <= headroom
            )
        return True

    def _level_at_gap_start(
        self,
        vehicle: Vehicle,
        indices: List[int],
        pos: int,
        chosen_length: Dict[int, int],
    ) -> int:
        level = vehicle.midnight_charge
        for earlier in range(pos):
            step_index = indices[earlier]
            step = self.steps[step_index]
            length = chosen_length[step_index]
            level = min(vehicle.battery_cap, level + length)
            level -= self.trip_energies[step["trip_id"]]
        return level

    # ------------------------------------------------------------------
    # Phase 2: joint charger/window placement with MRV backtracking
    # ------------------------------------------------------------------
    def _place_sessions(self) -> bool:
        pending = [
            index
            for index, options in enumerate(self.length_options)
            if any(length > 0 for length in options)
        ]
        return self._place_dfs(pending)

    def _place_dfs(self, pending: List[int]) -> bool:
        if time.monotonic() > self.deadline:
            raise ValidationError(
                "fleet scheduling search exceeded its time budget"
            )
        if not pending:
            return True
        # MRV: place the step with the fewest currently feasible windows.
        best_index: Optional[int] = None
        best_windows: List[Tuple[_Window, int]] = []
        for index in pending:
            windows = self._candidate_windows(index)
            if not windows:
                return False
            if best_index is None or len(windows) < len(best_windows):
                best_index = index
                best_windows = windows
                if len(windows) == 1:
                    break
        assert best_index is not None
        remaining = [i for i in pending if i != best_index]
        for window, _length in best_windows:
            self.busy[window.charger_id].append((window.start, window.end))
            self.busy[window.charger_id].sort()
            self.placed[best_index] = window
            if self._place_dfs(remaining):
                return True
            self.placed[best_index] = None
            self.busy[window.charger_id].remove((window.start, window.end))
        return False

    def _candidate_windows(
        self, step_index: int
    ) -> List[Tuple[_Window, int]]:
        step = self.steps[step_index]
        gap_start, gap_end = step["gap_start"], step["gap_end"]
        lengths = [
            length for length in self.length_options[step_index] if length > 0
        ]
        if not lengths or not self.charger_ids:
            return []
        seen: set = set()
        candidates: List[Tuple[_Window, int]] = []
        for charger_id in self.charger_ids:
            for run_start, run_end in self._free_runs(
                charger_id, gap_start, gap_end
            ):
                for length in lengths:
                    if length > run_end - run_start:
                        continue
                    # Try both edges of the free run: the earliest start is
                    # the compact canonical placement; the latest start hugs
                    # the departure boundary and can avoid an earlier session
                    # on the same charger.
                    for start in {run_start, run_end - length}:
                        if start < gap_start or start + length > gap_end:
                            continue
                        key = (charger_id, start, start + length)
                        if key in seen:
                            continue
                        seen.add(key)
                        candidates.append(
                            (_Window(charger_id, start, start + length), length)
                        )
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
