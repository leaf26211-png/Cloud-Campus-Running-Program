#!/usr/bin/env python3
"""
Simulate a tilted 400 m running-track loop on a connected iPhone/iPad.

Install:
    python -m pip install -U pymobiledevice3

Typical use:
    python ios_track_location_simulator.py

For iOS 17+ you may need to start tunneld in another terminal first, then run:
    python ios_track_location_simulator.py --tunnel
"""

from __future__ import annotations

import argparse
import contextlib
import importlib.util
import math
import os
import random
import subprocess
import sys
import time
from dataclasses import dataclass
from typing import Iterable


EARTH_RADIUS_M = 6_378_137.0
GCJ_A = 6_378_245.0
GCJ_EE = 0.00669342162296594323


@dataclass(frozen=True)
class LngLat:
    lng: float
    lat: float


@dataclass(frozen=True)
class LocalPoint:
    x: float  # meters east from center
    y: float  # meters north from center


# User-provided GCJ-02 coordinates.
TRACK_CENTER_GCJ02 = LngLat(120.08985979, 30.31118387)
MAJOR_ENDPOINT_A_GCJ02 = LngLat(120.08966665, 30.31197890)
MAJOR_ENDPOINT_B_GCJ02 = LngLat(120.09005293, 30.31038494)


def _transform_lat(lng: float, lat: float) -> float:
    ret = -100.0 + 2.0 * lng + 3.0 * lat + 0.2 * lat * lat
    ret += 0.1 * lng * lat + 0.2 * math.sqrt(abs(lng))
    ret += (20.0 * math.sin(6.0 * lng * math.pi) + 20.0 * math.sin(2.0 * lng * math.pi)) * 2.0 / 3.0
    ret += (20.0 * math.sin(lat * math.pi) + 40.0 * math.sin(lat / 3.0 * math.pi)) * 2.0 / 3.0
    ret += (160.0 * math.sin(lat / 12.0 * math.pi) + 320.0 * math.sin(lat * math.pi / 30.0)) * 2.0 / 3.0
    return ret


def _transform_lng(lng: float, lat: float) -> float:
    ret = 300.0 + lng + 2.0 * lat + 0.1 * lng * lng
    ret += 0.1 * lng * lat + 0.1 * math.sqrt(abs(lng))
    ret += (20.0 * math.sin(6.0 * lng * math.pi) + 20.0 * math.sin(2.0 * lng * math.pi)) * 2.0 / 3.0
    ret += (20.0 * math.sin(lng * math.pi) + 40.0 * math.sin(lng / 3.0 * math.pi)) * 2.0 / 3.0
    ret += (150.0 * math.sin(lng / 12.0 * math.pi) + 300.0 * math.sin(lng / 30.0 * math.pi)) * 2.0 / 3.0
    return ret


def _out_of_china(lng: float, lat: float) -> bool:
    return not (72.004 <= lng <= 137.8347 and 0.8293 <= lat <= 55.8271)


def wgs84_to_gcj02(point: LngLat) -> LngLat:
    if _out_of_china(point.lng, point.lat):
        return point
    dlat = _transform_lat(point.lng - 105.0, point.lat - 35.0)
    dlng = _transform_lng(point.lng - 105.0, point.lat - 35.0)
    radlat = point.lat / 180.0 * math.pi
    magic = math.sin(radlat)
    magic = 1 - GCJ_EE * magic * magic
    sqrt_magic = math.sqrt(magic)
    dlat = (dlat * 180.0) / ((GCJ_A * (1 - GCJ_EE)) / (magic * sqrt_magic) * math.pi)
    dlng = (dlng * 180.0) / (GCJ_A / sqrt_magic * math.cos(radlat) * math.pi)
    return LngLat(point.lng + dlng, point.lat + dlat)


def gcj02_to_wgs84(point: LngLat) -> LngLat:
    """Convert GCJ-02 coordinates to WGS-84 by subtracting the GCJ offset."""
    if _out_of_china(point.lng, point.lat):
        return point
    gcj = wgs84_to_gcj02(point)
    return LngLat(point.lng * 2 - gcj.lng, point.lat * 2 - gcj.lat)


def ll_to_local(point: LngLat, origin: LngLat) -> LocalPoint:
    lat0_rad = math.radians(origin.lat)
    x = math.radians(point.lng - origin.lng) * EARTH_RADIUS_M * math.cos(lat0_rad)
    y = math.radians(point.lat - origin.lat) * EARTH_RADIUS_M
    return LocalPoint(x, y)


def local_to_ll(point: LocalPoint, origin: LngLat) -> LngLat:
    lat0_rad = math.radians(origin.lat)
    lng = origin.lng + math.degrees(point.x / (EARTH_RADIUS_M * math.cos(lat0_rad)))
    lat = origin.lat + math.degrees(point.y / EARTH_RADIUS_M)
    return LngLat(lng, lat)


def ramanujan_ellipse_circumference(a: float, b: float) -> float:
    h = ((a - b) * (a - b)) / ((a + b) * (a + b))
    return math.pi * (a + b) * (1 + (3 * h) / (10 + math.sqrt(4 - 3 * h)))


def solve_minor_axis_for_circumference(a: float, target_m: float) -> float:
    """Find b where ellipse circumference is target_m, preserving the measured long axis."""
    if 4 * a > target_m:
        raise ValueError(
            f"The measured major semi-axis {a:.2f} m is too long for a {target_m:.1f} m ellipse."
        )
    lo, hi = 0.01, a
    for _ in range(80):
        mid = (lo + hi) / 2
        if ramanujan_ellipse_circumference(a, mid) < target_m:
            lo = mid
        else:
            hi = mid
    return (lo + hi) / 2


def build_track_points(
    *,
    points_per_lap: int,
    jitter_deg: float,
    clockwise: bool,
) -> tuple[list[LngLat], dict[str, float]]:
    center = gcj02_to_wgs84(TRACK_CENTER_GCJ02)
    endpoint_a = gcj02_to_wgs84(MAJOR_ENDPOINT_A_GCJ02)
    endpoint_b = gcj02_to_wgs84(MAJOR_ENDPOINT_B_GCJ02)

    a_local = ll_to_local(endpoint_a, center)
    b_local = ll_to_local(endpoint_b, center)
    dx = b_local.x - a_local.x
    dy = b_local.y - a_local.y
    major_axis_m = math.hypot(dx, dy)
    semi_major_m = major_axis_m / 2
    semi_minor_m = solve_minor_axis_for_circumference(semi_major_m, 400.0)
    theta = math.atan2(dy, dx)

    points: list[LngLat] = []
    direction = -1 if clockwise else 1
    for i in range(points_per_lap):
        t = direction * 2 * math.pi * i / points_per_lap
        x0 = semi_major_m * math.cos(t)
        y0 = semi_minor_m * math.sin(t)

        # Rotate the ellipse so its long axis matches the A -> B bearing.
        x = x0 * math.cos(theta) - y0 * math.sin(theta)
        y = x0 * math.sin(theta) + y0 * math.cos(theta)
        p = local_to_ll(LocalPoint(x, y), center)
        points.append(
            LngLat(
                p.lng + random.uniform(-jitter_deg, jitter_deg),
                p.lat + random.uniform(-jitter_deg, jitter_deg),
            )
        )

    return points, {
        "center_wgs84_lng": center.lng,
        "center_wgs84_lat": center.lat,
        "endpoint_a_wgs84_lng": endpoint_a.lng,
        "endpoint_a_wgs84_lat": endpoint_a.lat,
        "endpoint_b_wgs84_lng": endpoint_b.lng,
        "endpoint_b_wgs84_lat": endpoint_b.lat,
        "major_axis_m": major_axis_m,
        "semi_major_m": semi_major_m,
        "semi_minor_m": semi_minor_m,
        "rotation_degrees": math.degrees(theta),
        "ellipse_circumference_m": ramanujan_ellipse_circumference(semi_major_m, semi_minor_m),
    }


class LocationSetter:
    def __init__(
        self,
        *,
        backend: str,
        udid: str | None,
        tunnel: bool,
        rsd_host: str | None,
        rsd_port: int | None,
    ) -> None:
        self.backend = backend
        self.udid = udid
        self.tunnel = tunnel
        self.rsd_host = rsd_host
        self.rsd_port = rsd_port

        if importlib.util.find_spec("pymobiledevice3") is None:
            raise RuntimeError("Cannot import pymobiledevice3. Install it with: python -m pip install -U pymobiledevice3")
        if (self.rsd_host is None) != (self.rsd_port is None):
            raise RuntimeError("--rsd-host and --rsd-port must be provided together.")
        if self.tunnel and self.rsd_host:
            raise RuntimeError("--tunnel and --rsd-host/--rsd-port cannot be used together.")

    def set_location(self, point: LngLat) -> None:
        if self.backend == "embedded-cli":
            self._set_with_embedded_cli(point)
        else:
            self._set_with_subprocess_cli(point)

    def clear(self) -> None:
        with contextlib.suppress(Exception):
            self._run_cli([*self._location_command_prefix(), "clear", *self._device_options()])

    def _location_command_prefix(self) -> list[str]:
        # iOS 17+ uses DVT's LocationSimulation service. The older
        # `developer simulate-location` service is only for iOS < 17.
        if self.rsd_host or self.tunnel:
            return ["developer", "dvt", "simulate-location"]
        return ["developer", "simulate-location"]

    def _device_options(self) -> list[str]:
        if self.rsd_host and self.rsd_port:
            return ["--rsd", self.rsd_host, str(self.rsd_port)]
        if self.udid:
            return ["--udid", self.udid]
        if self.tunnel:
            return ["--tunnel", self.udid or ""]
        return []

    def _base_env(self) -> dict[str, str]:
        env = os.environ.copy()
        if self.udid:
            env["PYMOBILEDEVICE3_UDID"] = self.udid
        if self.tunnel:
            env["PYMOBILEDEVICE3_TUNNEL"] = self.udid or " "
        return env

    def _run_cli(self, args: list[str]) -> None:
        env = self._base_env()
        cmd = [sys.executable, "-m", "pymobiledevice3", "--no-color", *args]
        result = subprocess.run(cmd, env=env, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
        if result.returncode != 0:
            details = "\n".join(part.strip() for part in (result.stdout, result.stderr) if part.strip())
            raise RuntimeError(details or f"pymobiledevice3 failed with exit code {result.returncode}")

    def _set_with_subprocess_cli(self, point: LngLat) -> None:
        self._run_cli(
            [
                *self._location_command_prefix(),
                "set",
                *self._device_options(),
                f"{point.lat:.8f}",
                f"{point.lng:.8f}",
            ]
        )

    def _set_with_embedded_cli(self, point: LngLat) -> None:
        old_argv = sys.argv[:]
        old_udid = os.environ.get("PYMOBILEDEVICE3_UDID")
        old_tunnel = os.environ.get("PYMOBILEDEVICE3_TUNNEL")
        try:
            if self.udid:
                os.environ["PYMOBILEDEVICE3_UDID"] = self.udid
            if self.tunnel:
                os.environ["PYMOBILEDEVICE3_TUNNEL"] = self.udid or " "

            try:
                from pymobiledevice3.cli.cli import main  # type: ignore
            except ModuleNotFoundError:
                from pymobiledevice3.__main__ import main  # type: ignore

            sys.argv = [
                "pymobiledevice3",
                *self._location_command_prefix(),
                "set",
                *self._device_options(),
                f"{point.lat:.8f}",
                f"{point.lng:.8f}",
            ]
            try:
                main()
            except SystemExit as exc:
                if exc.code not in (0, None):
                    raise
        finally:
            sys.argv = old_argv
            _restore_env("PYMOBILEDEVICE3_UDID", old_udid)
            _restore_env("PYMOBILEDEVICE3_TUNNEL", old_tunnel)


def _restore_env(name: str, value: str | None) -> None:
    if value is None:
        os.environ.pop(name, None)
    else:
        os.environ[name] = value


def iter_forever(points: list[LngLat]) -> Iterable[tuple[int, LngLat]]:
    lap = 1
    while True:
        for point in points:
            yield lap, point
        lap += 1


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Inject a GCJ-02-corrected tilted 400 m running-track loop into iOS.")
    parser.add_argument("--udid", help="Target device UDID. Omit when only one USB device is connected.")
    parser.add_argument("--tunnel", action="store_true", help="Use pymobiledevice3 tunnel mode, usually needed for iOS 17+.")
    parser.add_argument("--rsd-host", help="RemoteServiceDiscovery host printed by pymobiledevice3 remote tunneld.")
    parser.add_argument("--rsd-port", type=int, help="RemoteServiceDiscovery port printed by pymobiledevice3 remote tunneld.")
    parser.add_argument(
        "--backend",
        choices=("subprocess-cli", "embedded-cli"),
        default="subprocess-cli",
        help="Injection method. subprocess-cli is more stable; embedded-cli calls pymobiledevice3's Python main().",
    )
    parser.add_argument(
        "--target-speed-mps",
        type=float,
        default=5.0,
        help="Target average speed in meters per second. Default 5.0 m/s means one 400 m lap takes about 80 s.",
    )
    parser.add_argument(
        "--points-per-lap",
        type=int,
        help="GPS points generated for each 400 m lap. Defaults to a value calculated from target speed and delay range.",
    )
    parser.add_argument("--jitter-deg", type=float, default=0.000005, help="Random +/- longitude/latitude jitter per point.")
    parser.add_argument("--min-delay", type=float, default=0.9, help="Minimum seconds between two location updates.")
    parser.add_argument("--max-delay", type=float, default=1.4, help="Maximum seconds between two location updates.")
    parser.add_argument("--clockwise", action="store_true", help="Run clockwise instead of counter-clockwise.")
    parser.add_argument("--dry-run", action="store_true", help="Print generated geometry and first points without touching iOS.")
    parser.add_argument("--no-clear-on-exit", action="store_true", help="Do not clear simulated location when the script exits.")
    return parser.parse_args()


def main() -> int:
    args = parse_args()
    if args.min_delay <= 0 or args.max_delay < args.min_delay:
        raise SystemExit("Delay range must satisfy: 0 < --min-delay <= --max-delay.")
    if args.target_speed_mps <= 0:
        raise SystemExit("--target-speed-mps must be greater than 0.")

    avg_delay = (args.min_delay + args.max_delay) / 2
    points_per_lap = args.points_per_lap
    if points_per_lap is None:
        target_lap_seconds = 400.0 / args.target_speed_mps
        points_per_lap = max(8, round(target_lap_seconds / avg_delay))
    if points_per_lap < 8:
        raise SystemExit("--points-per-lap must be at least 8.")

    points, info = build_track_points(
        points_per_lap=points_per_lap,
        jitter_deg=args.jitter_deg,
        clockwise=args.clockwise,
    )

    print("Track geometry after GCJ-02 -> WGS-84 conversion:")
    for key, value in info.items():
        print(f"  {key}: {value:.8f}")
    print(f"  points_per_lap: {len(points)}")
    print(f"  delay_seconds: random {args.min_delay:.2f} .. {args.max_delay:.2f}")
    print(f"  target_speed_mps: {args.target_speed_mps:.2f}")
    print(f"  estimated_lap_seconds: {len(points) * avg_delay:.2f}")

    if args.dry_run:
        print("\nFirst 10 generated WGS-84 points sent to iOS as latitude longitude:")
        for point in points[:10]:
            print(f"  {point.lat:.8f} {point.lng:.8f}")
        return 0

    setter = LocationSetter(
        backend=args.backend,
        udid=args.udid,
        tunnel=args.tunnel,
        rsd_host=args.rsd_host,
        rsd_port=args.rsd_port,
    )
    print("\nStarting iOS location simulation. Press Ctrl+C to stop.")
    try:
        last_lap = 0
        for lap, point in iter_forever(points):
            if lap != last_lap:
                last_lap = lap
                print(f"\nLap {lap} started")
            setter.set_location(point)
            print(f"  {point.lat:.8f}, {point.lng:.8f}")
            time.sleep(random.uniform(args.min_delay, args.max_delay))
    except KeyboardInterrupt:
        print("\nStopped by user.")
    finally:
        if not args.no_clear_on_exit:
            print("Clearing simulated iOS location...")
            setter.clear()

    return 0


if __name__ == "__main__":
    raise SystemExit(main())
