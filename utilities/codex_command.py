"""Tell the interactive Codex CLI invocations from the others."""

from __future__ import annotations


PASSTHROUGH_COMMANDS = {
    "agents",
    "app",
    "app-server",
    "apply",
    "a",
    "archive",
    "cloud",
    "completion",
    "debug",
    "delete",
    "doctor",
    "e",
    "exec",
    "exec-server",
    "features",
    "help",
    "login",
    "logout",
    "mcp",
    "mcp-server",
    "migrate-rollouts",
    "plugin",
    "queue",
    "remote-control",
    "review",
    "sandbox",
    "unarchive",
    "update",
}
INTERACTIVE_COMMANDS = {"resume", "fork"}
VALUE_OPTIONS = {
    "-a",
    "--add-dir",
    "--ask-for-approval",
    "-c",
    "--cd",
    "--config",
    "-C",
    "--disable",
    "--enable",
    "-i",
    "--image",
    "--local-provider",
    "-m",
    "--model",
    "-p",
    "--profile",
    "--remote",
    "--remote-auth-token-env",
    "-s",
    "--sandbox",
}
PASSTHROUGH_FLAGS = {"-h", "--help", "-V", "--version"}


def _first_positional(args: list[str]) -> str | None:
    index = 0
    while index < len(args):
        value = args[index]
        if value == "--":
            return args[index + 1] if index + 1 < len(args) else None
        if value in VALUE_OPTIONS:
            index += 2
            continue
        if any(value.startswith(option + "=") for option in VALUE_OPTIONS if option.startswith("--")):
            index += 1
            continue
        if value.startswith("-"):
            index += 1
            continue
        return value
    return None


def interactive(args: list[str]) -> bool:
    """Whether `codex <args>` opens a window of its own on this terminal."""
    if any(value == "--remote" or value.startswith("--remote=") for value in args):
        return False
    if any(value in PASSTHROUGH_FLAGS for value in args):
        return False
    command = _first_positional(args)
    return command in INTERACTIVE_COMMANDS or command not in PASSTHROUGH_COMMANDS
