"""订单回放与空车调度。只使用 Python 标准库。"""

from collections import Counter, defaultdict, deque
import csv
from dataclasses import dataclass
import gzip
from numbers import Integral
from pathlib import Path

DATA_DIR = Path(__file__).resolve().parent / "data"
STEP_MINUTES = 5
HORIZON_STEPS = 72
MAX_WAIT_STEPS = 3
DEFAULT_DECISION_STEPS = 3
SPLITS = ("train", "validation", "test")


@dataclass(frozen=True)
class Move:
    origin: int
    destination: int
    vehicles: int


@dataclass(frozen=True)
class ObservedOrder:
    request_step: int
    origin: int
    destination: int


@dataclass(frozen=True)
class Observation:
    episode_id: str
    step: int
    minute: int
    idle: tuple
    waiting: tuple
    requests_since_last_decision: tuple
    estimated_arrivals: tuple
    overdue_arrivals: tuple


@dataclass(frozen=True)
class Order:
    request_step: int
    origin: int
    destination: int
    nominal_trip_steps: int
    actual_trip_steps: int
    fare: float
    passenger_cost: float

    def observable(self):
        return ObservedOrder(self.request_step, self.origin, self.destination)


@dataclass(frozen=True)
class Episode:
    episode_id: str
    initial_idle: tuple
    orders_by_step: tuple


@dataclass(frozen=True)
class Region:
    zone: int
    row: int
    column: int


def load_regions(data_dir=DATA_DIR):
    with (Path(data_dir) / "regions.csv").open(encoding="utf-8", newline="") as file:
        return tuple(Region(int(row["zone"]), int(row["row"]), int(row["column"]))
                     for row in csv.DictReader(file))


def iter_episodes(split, data_dir=DATA_DIR, limit=None):
    """Read the named split in file order, one complete episode at a time."""
    if split not in SPLITS:
        raise ValueError(f"Unknown split: {split}")
    if limit is not None and (not isinstance(limit, Integral) or limit < 1):
        raise ValueError("limit must be a positive integer")
    data_dir = Path(data_dir)
    with (data_dir / "episodes.csv").open(encoding="utf-8", newline="") as file:
        initial = {}
        for row in csv.DictReader(file):
            if row["split"] == split:
                initial.setdefault(row["episode_id"], []).append(
                    (int(row["zone"]), int(row["initial_idle"])))
    with gzip.open(data_dir / f"orders_{split}.csv.gz", "rt", encoding="utf-8", newline="") as file:
        current = None
        grouped = None
        emitted = 0
        for row in csv.DictReader(file):
            key = row["episode_id"]
            if key != current:
                if current is not None:
                    yield Episode(current, tuple(n for _, n in sorted(initial[current])),
                                  tuple(tuple(jobs) for jobs in grouped))
                    emitted += 1
                    if limit is not None and emitted == limit:
                        return
                current = key
                grouped = [[] for _ in range(HORIZON_STEPS)]
            order = Order(
                int(row["request_step"]), int(row["origin"]), int(row["destination"]),
                int(row["nominal_trip_steps"]), int(row["actual_trip_steps"]),
                float(row["fare"]), float(row["passenger_cost"]),
            )
            grouped[order.request_step].append(order)
        if current is not None:
            yield Episode(current, tuple(n for _, n in sorted(initial[current])),
                          tuple(tuple(jobs) for jobs in grouped))


class Simulator:
    """step(moves) -> (next_observation, reward, done, info).

    Trip durations and requests after the decision time stay in the simulator.
    One decision can submit any number of valid OD/count instructions.
    """

    def __init__(self, episode, regions, decision_steps=DEFAULT_DECISION_STEPS):
        if not isinstance(decision_steps, Integral) or not 1 <= decision_steps <= HORIZON_STEPS:
            raise ValueError("decision_steps must be an integer between 1 and 72")
        self.episode_id = episode.episode_id
        self.decision_steps = decision_steps
        self._positions = {r.zone: (r.row, r.column) for r in regions}
        self._orders = episode.orders_by_step
        self._idle = list(episode.initial_idle)
        self._fleet = sum(self._idle)
        self._waiting = [deque() for _ in self._idle]
        self._arrival_events = defaultdict(list)
        self._eta = Counter()
        self._observed = []
        self._step = 0
        self._busy = 0
        self._served = self._cancelled = self._wait_steps = 0
        self._revenue = self._passenger_cost = self._move_cost = self._profit = 0.
        self._moves = 0
        self.done = False
        self._process_tick()

    def _schedule_arrivals(self, actual, estimated, zone, vehicles):
        self._arrival_events[actual].append((estimated, zone, vehicles))
        self._eta[estimated, zone] += vehicles
        self._busy += vehicles

    def _process_tick(self):
        tick = self._step
        for due, zone, vehicles in self._arrival_events.pop(tick, ()):
            self._idle[zone] += vehicles
            self._busy -= vehicles
            self._eta[due, zone] -= vehicles
            if self._eta[due, zone] == 0:
                del self._eta[due, zone]
        for order in self._orders[tick]:
            self._observed.append(order.observable())
            self._waiting[order.origin].append(order)
        for zone, queue in enumerate(self._waiting):
            while queue and tick - queue[0].request_step >= MAX_WAIT_STEPS:
                queue.popleft()
                self._cancelled += 1
            for _ in range(min(self._idle[zone], len(queue))):
                order = queue.popleft()
                self._idle[zone] -= 1
                self._schedule_arrivals(tick + order.actual_trip_steps,
                                        tick + order.nominal_trip_steps,
                                        order.destination, 1)
                self._served += 1
                self._wait_steps += tick - order.request_step + 1
                self._revenue += order.fare
                self._passenger_cost += order.passenger_cost
                self._profit += order.fare - order.passenger_cost

    def observe(self):
        waiting = tuple(order.observable() for queue in self._waiting for order in queue)
        future = tuple((due, zone, n) for (due, zone), n in sorted(self._eta.items())
                       if due > self._step)
        overdue = tuple((due, zone, n) for (due, zone), n in sorted(self._eta.items())
                        if due <= self._step)
        return Observation(self.episode_id, self._step, STEP_MINUTES * self._step,
                           tuple(self._idle), waiting, tuple(self._observed), future, overdue)

    def step(self, moves):
        if self.done:
            raise RuntimeError("The episode is finished")
        moves = tuple(moves)
        outgoing = Counter()
        for move in moves:
            if not isinstance(move, Move):
                raise TypeError("Each instruction must be a Move")
            if any(isinstance(x, bool) or not isinstance(x, Integral)
                   for x in (move.origin, move.destination, move.vehicles)):
                raise ValueError("Move fields must be integers")
            if (move.origin not in self._positions or move.destination not in self._positions
                    or move.origin == move.destination or move.vehicles <= 0):
                raise ValueError(f"Invalid move: {move}")
            outgoing[move.origin] += move.vehicles
        for origin, vehicles in outgoing.items():
            if vehicles > self._idle[origin]:
                raise ValueError(f"Zone {origin} only has {self._idle[origin]} idle vehicles")

        before = self._profit
        for origin, vehicles in outgoing.items():
            self._idle[origin] -= vehicles
        for move in moves:
            start = self._positions[move.origin]
            end = self._positions[move.destination]
            distance = abs(start[0] - end[0]) + abs(start[1] - end[1])
            due = self._step + 1 + distance
            self._schedule_arrivals(due, due, move.destination, move.vehicles)
            cost = (.75 + .85 * distance) * move.vehicles
            self._move_cost += cost
            self._profit -= cost
            self._moves += move.vehicles

        self._observed = []
        for _ in range(self.decision_steps):
            self._step += 1
            if self._step == HORIZON_STEPS:
                self.done = True
                break
            self._process_tick()
        assert sum(self._idle) + self._busy == self._fleet
        return self.observe(), self._profit - before, self.done, {"episode_id": self.episode_id}

    def metrics(self):
        if not self.done:
            raise RuntimeError("Final metrics require a finished episode")
        requests = sum(map(len, self._orders))
        pending = sum(map(len, self._waiting))
        assert self._served + self._cancelled + pending == requests
        return {
            "requests": requests, "served_orders": self._served,
            "service_rate": self._served / requests if requests else 0.,
            "net_profit": self._profit, "passenger_revenue": self._revenue,
            "passenger_cost": self._passenger_cost, "empty_move_cost": self._move_cost,
            "empty_vehicle_moves": self._moves, "cancelled_orders": self._cancelled,
            "waiting_orders_at_end": pending,
        }
