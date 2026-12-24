"""Follow the drones of one order, one at a time.

Wing splits a larger order into packages and flies each on its own drone. The
entities describe a single drone, so this picks which one: it follows a drone
until it delivers, keeps "delivered" up for ``HANDOFF``, then moves to the next.
It has no Home Assistant dependencies so it can be unit-tested on its own.
"""
from __future__ import annotations

from dataclasses import dataclass, field, replace
from datetime import datetime, timedelta

from .const import STATUS_ARRIVING, STATUS_DELIVERED, STATUS_EN_ROUTE
from .models import LiveTracking, PackageTracking

# How long a delivered drone stays on display before the next one takes over.
HANDOFF = timedelta(seconds=30)

_AIRBORNE = (STATUS_EN_ROUTE, STATUS_ARRIVING)


def _rank(package: PackageTracking) -> int:
    """Lower is more interesting: just delivered, then airborne, then waiting."""
    if package.status == STATUS_DELIVERED:
        return 0
    return 1 if package.status in _AIRBORNE else 2


def _eta(package: PackageTracking) -> float:
    return package.eta_at.timestamp() if package.eta_at else float("inf")


@dataclass(slots=True)
class DroneFollower:
    """Which drone of an order is on display, and which have delivered."""

    order_id: str | None = None
    delivered: list[str] = field(default_factory=list)  # package ids, in order
    current: str | None = None
    hold_until: datetime | None = None

    def end_hold(self) -> None:
        """Move on from a delivered drone right away."""
        self.hold_until = None

    def follow(
        self, order_id: str | None, live: LiveTracking, now: datetime
    ) -> LiveTracking:
        """Return the tracking answer narrowed to the drone to show."""
        packages = {package.package_id: package for package in live.packages}
        if not packages:
            return live

        if order_id != self.order_id:
            self.order_id = order_id
            self.current = self.hold_until = None
            # Seen for the first time partway through: earlier drones are old news.
            done = [p for p in live.packages if p.status == STATUS_DELIVERED]
            self.delivered = (
                [p.package_id for p in sorted(done, key=_eta)]
                if len(done) < len(packages)
                else []
            )

        waiting = [p for p in live.packages if p.package_id not in self.delivered]
        holding = self.hold_until is not None and now < self.hold_until
        if self.delivered and (holding or not waiting):
            # Still showing the last delivery, or there is nothing left to fly.
            shown = packages.get(self.delivered[-1])
            if shown is None:
                shown = PackageTracking(self.delivered[-1], STATUS_DELIVERED)
            shown = replace(shown, status=STATUS_DELIVERED)
            number = len(self.delivered)
        else:
            self.hold_until = None
            # Stay on the current drone unless another one is further along.
            shown = min(
                waiting,
                key=lambda p: (_rank(p), p.package_id != self.current, _eta(p)),
            )
            self.current = shown.package_id
            number = len(self.delivered) + 1
            if shown.status == STATUS_DELIVERED:
                self.delivered.append(shown.package_id)
                waiting.remove(shown)
                if waiting:
                    self.hold_until = now + HANDOFF

        more = shown.status == STATUS_DELIVERED and bool(waiting)
        return replace(
            live,
            status=shown.status,
            # The delivered drone's ETA would only hide the next one's countdown.
            eta_minutes=None if more else shown.eta_minutes,
            latitude=shown.latitude,
            longitude=shown.longitude,
            package_id=shown.package_id,
            drone=number,
            drones=max(len(packages), number),
            more_to_come=more,
        )
