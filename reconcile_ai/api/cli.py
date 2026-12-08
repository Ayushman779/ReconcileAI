"""Initialize, check or serve the local native IAT API."""

import argparse
from importlib import metadata
import json
import sys

from reconcile_ai.api.settings import ServiceConfigError, initialize_service_credentials, load_service_settings


def check_service_environment():
    from reconcile_ai.agents.runner import check_environment
    from reconcile_ai.policy.cli import check_setup
    try:
        service_version = metadata.version("iat-service-sdk")
    except metadata.PackageNotFoundError:
        service_version = None
    try:
        load_service_settings()
        credentials = "CONFIGURED"
    except ServiceConfigError:
        credentials = "NOT_INITIALIZED"
    agent, policies = check_environment(), check_setup()
    ready = service_version == "1.1.26" and agent["ready_for_agent_build"] and policies["ready"] and credentials == "CONFIGURED"
    return {"ready": ready, "python": sys.version.split()[0], "service_sdk": service_version,
            "agent_config": agent["configuration"], "policy_sdk_preview": policies.get("offline_preview"),
            "local_api_credentials": credentials, "model_run": "NOT_PERFORMED", "database_connection": "NOT_CHECKED",
            "bind_host": "127.0.0.1", "default_port": 8014, "workers": 1}


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    modes = parser.add_mutually_exclusive_group(required=True)
    modes.add_argument("--init", action="store_true", help="Generate excluded local API credentials without printing the key")
    modes.add_argument("--check", action="store_true", help="Offline SDK/configuration checks")
    modes.add_argument("--serve", action="store_true", help="Serve on localhost with one worker")
    parser.add_argument("--port", type=int, default=8014)
    args = parser.parse_args(argv)
    try:
        if args.init:
            print(json.dumps(initialize_service_credentials(), indent=2))
            return 0
        if args.check:
            result = check_service_environment()
            print(json.dumps(result, indent=2))
            return 0 if result["ready"] else 2
        if not 1024 <= args.port <= 65535:
            raise ServiceConfigError("INVALID_PORT")
        if not check_service_environment()["ready"]:
            raise ServiceConfigError("SERVICE_ENVIRONMENT_NOT_READY")
        import uvicorn
        uvicorn.run("reconcile_ai.api.routes:create_app", factory=True, host="127.0.0.1", port=args.port,
                    workers=1, access_log=False, proxy_headers=False, log_level="warning")
        return 0
    except (ServiceConfigError, OSError):
        print(json.dumps({"status": "ERROR", "error_code": "SERVICE_SETUP_INCOMPLETE"}), file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
