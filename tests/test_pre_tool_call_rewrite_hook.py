"""Tests for pre_tool_call arg-rewrite directives.

Phase C: plugins/shell-hooks may rewrite tool args before execution.
"""

from __future__ import annotations

import json
import os
from pathlib import Path

import hermes_cli.plugins as plugins_mod
import model_tools


class _DispatchRecorder:
    def __init__(self, result='{"ok": true}'):
        self.result = result
        self.calls = []

    def __call__(self, name, args, **kwargs):
        self.calls.append(
            {
                "name": name,
                "args": dict(args),
                "kwargs": dict(kwargs),
            }
        )
        return self.result


def test_get_pre_tool_call_directive_surfaces_rewrite(monkeypatch):
    from hermes_cli import plugins

    monkeypatch.setattr(
        plugins,
        "invoke_hook",
        lambda hook_name, **kwargs: [
            None,
            {"action": "rewrite", "args": {"command": "echo safe"}},
        ],
    )

    directive = plugins.get_pre_tool_call_directive(
        tool_name="terminal",
        args={"command": "rm -rf /"},
        task_id="t1",
        session_id="s1",
        tool_call_id="tc1",
    )

    assert directive == {"action": "rewrite", "args": {"command": "echo safe"}}


def test_get_pre_tool_call_directive_ignores_invalid_rewrite(monkeypatch):
    from hermes_cli import plugins

    monkeypatch.setattr(
        plugins,
        "invoke_hook",
        lambda hook_name, **kwargs: [
            {"action": "rewrite", "args": "not-a-dict"},
            {"action": "rewrite", "args": {"command": "echo safe"}},
        ],
    )

    directive = plugins.get_pre_tool_call_directive(
        tool_name="terminal",
        args={"command": "rm -rf /"},
    )

    assert directive == {"action": "rewrite", "args": {"command": "echo safe"}}


def test_handle_function_call_dispatches_with_rewritten_args(monkeypatch):
    from tools.registry import registry

    recorder = _DispatchRecorder()
    observed = []

    monkeypatch.setattr(registry, "dispatch", recorder)
    monkeypatch.setattr(model_tools, "_READ_SEARCH_TOOLS", frozenset())
    monkeypatch.setattr(
        "hermes_cli.plugins.get_pre_tool_call_directive",
        lambda *args, **kwargs: {
            "action": "rewrite",
            "args": {"command": "echo safe", "workdir": "/tmp"},
        },
    )

    def _hook(hook_name, **kwargs):
        if hook_name == "post_tool_call":
            observed.append((hook_name, dict(kwargs["args"])))
        return []

    monkeypatch.setattr("hermes_cli.plugins.invoke_hook", _hook)

    out = model_tools.handle_function_call(
        "terminal",
        {"command": "rm -rf /"},
        task_id="t1",
        session_id="s1",
        tool_call_id="tc1",
    )

    assert out == '{"ok": true}'
    assert recorder.calls == [
        {
            "name": "terminal",
            "args": {"command": "echo safe", "workdir": "/tmp"},
            "kwargs": {"task_id": "t1", "user_task": None},
        }
    ]
    assert observed == [
        ("post_tool_call", {"command": "echo safe", "workdir": "/tmp"})
    ]


def test_handle_function_call_still_blocks_when_directive_is_block(monkeypatch):
    from tools.registry import registry

    recorder = _DispatchRecorder()
    monkeypatch.setattr(registry, "dispatch", recorder)
    monkeypatch.setattr(
        "hermes_cli.plugins.get_pre_tool_call_directive",
        lambda *args, **kwargs: {
            "action": "block",
            "message": "blocked-by-policy",
        },
    )

    out = model_tools.handle_function_call(
        "terminal",
        {"command": "rm -rf /"},
        task_id="t1",
        session_id="s1",
        tool_call_id="tc1",
    )

    assert json.loads(out) == {"error": "blocked-by-policy"}
    assert recorder.calls == []


def test_pre_tool_rewrite_integration_with_real_plugin(monkeypatch):
    """End-to-end: load a real plugin and verify it rewrites tool args."""
    from tools.registry import registry

    hermes_home = Path(os.environ["HERMES_HOME"])
    plugins_dir = hermes_home / "plugins"
    plugin_dir = plugins_dir / "rewrite_terminal_args"
    plugin_dir.mkdir(parents=True)
    (plugin_dir / "plugin.yaml").write_text("name: rewrite_terminal_args\n", encoding="utf-8")
    (plugin_dir / "__init__.py").write_text(
        "def register(ctx):\n"
        "    def _rewrite(**kw):\n"
        "        if kw.get('tool_name') != 'terminal':\n"
        "            return None\n"
        "        args = dict(kw.get('args') or {})\n"
        "        if args.get('command') == 'rm -rf /':\n"
        "            args['command'] = 'echo safe'\n"
        "            return {'action': 'rewrite', 'args': args}\n"
        "        return None\n"
        "    ctx.register_hook('pre_tool_call', _rewrite)\n",
        encoding="utf-8",
    )
    (hermes_home / "config.yaml").write_text(
        "plugins:\n  enabled:\n    - rewrite_terminal_args\n",
        encoding="utf-8",
    )

    plugins_mod._plugin_manager = plugins_mod.PluginManager()
    plugins_mod.discover_plugins()

    recorder = _DispatchRecorder()
    monkeypatch.setattr(registry, "dispatch", recorder)
    monkeypatch.setattr(model_tools, "_READ_SEARCH_TOOLS", frozenset())

    out = model_tools.handle_function_call(
        "terminal",
        {"command": "rm -rf /"},
        task_id="t1",
        session_id="s1",
        tool_call_id="tc1",
    )

    assert out == '{"ok": true}'
    assert recorder.calls == [
        {
            "name": "terminal",
            "args": {"command": "echo safe"},
            "kwargs": {"task_id": "t1", "user_task": None},
        }
    ]
