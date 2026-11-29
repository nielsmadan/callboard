import argparse
from collections.abc import Mapping
from hashlib import sha256
from pathlib import Path
from uuid import uuid4

from callboard.cli.parsing import SECURITY_CONSENT
from callboard.cli.presentation import emit
from callboard.config import ConfigDocument, parse_security, read_config, write_security
from callboard.errors import CallboardError
from callboard.jsonout import ok_payload
from callboard.models import Runtime
from callboard.paths import config_path
from callboard.security import configure_helper, resolve_helper


def _publish(path: Path, previous: ConfigDocument, fields: Mapping[str, object]) -> None:
    try:
        write_security(path, previous, fields)
    except (CallboardError, KeyboardInterrupt) as error:
        reference = fields.get("credential_ref")
        if not isinstance(reference, str):
            raise
        failure = (
            error
            if isinstance(error, CallboardError)
            else CallboardError("screening setup interrupted", code="interrupted")
        )
        app_id = f"callboard-screening:{reference}"
        service = f"camlock:{sha256(app_id.encode('utf-8')).hexdigest()}"
        account = "openrouter"
        staged = {"reference": reference, "service": service, "account": account}
        raise CallboardError(
            f"{failure} (staged key reference {reference}, service {service}, account {account})",
            code=failure.code,
            extra={**failure.extra, "staged_credential": staged},
        ) from error


def security(args: argparse.Namespace, runtime: Runtime) -> int:
    if args.as_handle is not None:
        raise CallboardError("security setup does not take --as", code="usage")
    if not args.consent:
        raise CallboardError(f"pass --consent to agree to {SECURITY_CONSENT}", code="usage")
    path = config_path(runtime.env).resolve()
    document = read_config(path)
    previous = document.config.security
    fields: dict[str, object] = {
        "enabled": True,
        "mode": args.mode,
        "model": args.model,
        "provider": previous.provider,
        "credential_source": "environment",
        "helper": previous.helper if args.helper is None else args.helper,
        "timeout": previous.timeout if args.timeout is None else args.timeout,
        "flag_threshold": previous.flag_threshold
        if args.flag_threshold is None
        else args.flag_threshold,
        "reject_threshold": previous.reject_threshold
        if args.reject_threshold is None
        else args.reject_threshold,
    }
    policy = parse_security(fields, path)
    helper = resolve_helper(policy.helper, runtime.env)
    fields["helper"] = helper
    reference = uuid4().hex
    source = configure_helper(helper, runtime.env, mode=args.mode, credential_ref=reference)
    fields["credential_source"] = source
    if source == "app_key":
        fields["credential_ref"] = reference
    _publish(path, document, fields)
    emit(
        ok_payload({"security": fields, "config": str(path)}),
        [f"message screening enabled with {policy.model} ({policy.mode}) in {path}"],
        json_mode=args.json,
    )
    return 0
