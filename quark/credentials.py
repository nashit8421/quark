"""Resolve explicitly configured credentials on the client host."""

import os
import pwd
import re
import subprocess
import sys


def resolve_key(environment_name: str | None = None, reference: str | None = None) -> str | None:
    if environment_name is not None and reference is not None:
        raise ValueError("Choose either a key environment variable or a credential reference.")
    if reference is None and environment_name is None:
        return None
    source = reference if reference is not None else f"env:{environment_name}"
    kind, separator, target = source.partition(":")
    if not separator or not target:
        raise ValueError("Credential references use env:VARIABLE or keychain:SERVICE.")
    if kind == "env":
        if not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", target):
            raise ValueError("Invalid credential environment variable name.")
        key = os.environ.get(target)
        if not key:
            raise ValueError(f"The selected environment variable {target!r} is unset or empty.")
    elif kind == "keychain":
        if sys.platform != "darwin":
            raise ValueError("Keychain credential references require macOS.")
        if not target.isprintable() or len(target) > 200:
            raise ValueError("Invalid Keychain service name.")
        account = pwd.getpwuid(os.getuid()).pw_name
        try:
            result = subprocess.run(
                ["/usr/bin/security", "find-generic-password", "-s", target, "-a", account, "-w"],
                stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                text=True, timeout=15, check=True,
            )
        except (subprocess.CalledProcessError, subprocess.TimeoutExpired) as exc:
            raise ValueError("Could not read the configured macOS Keychain credential.") from exc
        key = result.stdout.removesuffix("\n")
    else:
        raise ValueError("Credential references use env:VARIABLE or keychain:SERVICE.")
    if not key or not key.isascii() or not key.isprintable() or " " in key:
        raise ValueError("The selected API key must be printable ASCII without spaces.")
    return key
