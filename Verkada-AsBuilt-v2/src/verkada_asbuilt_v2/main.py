import argparse
from pathlib import Path
from typing import Tuple

from .client import CollectConfig, collect_cameras_run, collect_run
from .reporting import generate_report


def _split_csv_values(value: str) -> Tuple[str, ...]:
    parts = [x.strip() for x in value.split(",")]
    return tuple(x for x in parts if x)


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="Verkada AsBuilt v2")
    sub = parser.add_subparsers(dest="command", required=True)

    def add_collect_args(p: argparse.ArgumentParser) -> None:
        p.add_argument("--api-key", required=True, help="Verkada API key")
        p.add_argument("--base-url", default="https://api.verkada.com")
        p.add_argument("--token-header", default="x-verkada-auth")
        p.add_argument("--output-root", default="output")
        p.add_argument("--include-visitors", action="store_true")
        p.add_argument("--skip-user-details", action="store_true")
        p.add_argument("--skip-group-details", action="store_true")
        p.add_argument("--rate-limit-ms", type=int, default=120)
        p.add_argument(
            "--camera-endpoints",
            default="/cameras/v1/devices,/cameras/v1/cameras",
            help="Comma-separated list of candidate camera endpoints",
        )
        p.add_argument(
            "--alarm-keycode-endpoints",
            default="/alarms/v1/sites/{site_id}/keycodes,/alarms/v1/site/{site_id}/keycodes,/alarms/v1/keycodes",
            help="Comma-separated list of candidate alarm keycode endpoints",
        )
        p.add_argument(
            "--camera-snapshot-endpoints",
            default="/cameras/v1/footage/thumbnails/latest,/cameras/v1/footage/thumbnails/latest/{camera_id},/cameras/v1/footage/thumbnails,/cameras/v1/footage/thumbnails/{camera_id},/cameras/v1/footage/thumbnails/link",
            help="Comma-separated list of candidate camera snapshot endpoints",
        )
        p.add_argument(
            "--verbose-camera",
            action="store_true",
            help="Print detailed camera snapshot attempts",
        )

    collect_cmd = sub.add_parser("collect", help="Collect raw data from Verkada APIs")
    add_collect_args(collect_cmd)

    cameras_cmd = sub.add_parser("cameras", help="Camera-only diagnostics collection")
    add_collect_args(cameras_cmd)
    cameras_cmd.set_defaults(verbose_camera=True)

    report_cmd = sub.add_parser("report", help="Generate report from an existing run folder")
    report_cmd.add_argument("--run-folder", required=True, help="Path to run folder containing raw data")

    all_cmd = sub.add_parser("all", help="Collect and then generate report")
    add_collect_args(all_cmd)
    return parser


def _config_from_args(args: argparse.Namespace) -> CollectConfig:
    return CollectConfig(
        api_key=args.api_key,
        base_url=args.base_url,
        token_header=args.token_header,
        output_root=args.output_root,
        include_visitors=bool(args.include_visitors),
        include_per_user_details=not bool(args.skip_user_details),
        include_group_details=not bool(args.skip_group_details),
        rate_limit_ms=int(args.rate_limit_ms),
        camera_endpoint_candidates=_split_csv_values(args.camera_endpoints),
        alarm_keycode_endpoint_candidates=_split_csv_values(args.alarm_keycode_endpoints),
        camera_snapshot_endpoint_candidates=_split_csv_values(args.camera_snapshot_endpoints),
        verbose_camera=bool(getattr(args, "verbose_camera", False)),
    )


def main() -> None:
    args = build_parser().parse_args()

    if args.command == "collect":
        run_folder = collect_run(_config_from_args(args))
        print(f"Collection complete: {run_folder}")
        return

    if args.command == "cameras":
        run_folder = collect_cameras_run(_config_from_args(args))
        print(f"Camera diagnostics collection complete: {run_folder}")
        return

    if args.command == "report":
        report_path = generate_report(Path(args.run_folder))
        print(f"Report generated: {report_path}")
        return

    if args.command == "all":
        run_folder = collect_run(_config_from_args(args))
        report_path = generate_report(run_folder)
        print(f"Collection complete: {run_folder}")
        print(f"Report generated: {report_path}")
        return

    raise RuntimeError(f"Unsupported command: {args.command}")


if __name__ == "__main__":
    main()
