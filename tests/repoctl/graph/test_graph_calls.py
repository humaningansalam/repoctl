from __future__ import annotations

import json
from pathlib import Path
from textwrap import dedent
from types import SimpleNamespace

from tools.repoctl.cli import main
from tools.repoctl.code_index import CodeIndexEntry
from tools.repoctl.graph_model import file_id, symbol_id
from tools.repoctl.graph_typescript_provider import build_typescript_semantics
from tools.repoctl.repositories import RepoTarget
from tests.repoctl.graph.test_graph_build import _materialize, _snapshot
from tests.repoctl.workspace.test_check import write_workspace
from tests.repoctl.repository.test_repositories import init_repo

def test_typescript_provider_rejects_malformed_success_payload(
    tmp_path: Path,
    monkeypatch,
) -> None:
    write_workspace(tmp_path)
    repo = tmp_path / "repos"
    init_repo(repo)
    source = repo / "src/app.ts"
    source.parent.mkdir()
    source.write_text("export const value = 1;\n", encoding="utf-8")
    entry = CodeIndexEntry(path='src/app.ts', workspace_path='repos/src/app.ts', language='typescript', classification='source', symbols=[], imports=[], calls=[])
    compiler = tmp_path / "typescript.js"
    symbol = {
        "provider_symbol_id": "src/app.ts:value",
        "language": "typescript",
        "kind": "variable",
        "name": "value",
        "qualified_name": "value",
        "anchor": {
            "path": "src/app.ts",
            "start_line": 1,
            "start_col": 13,
            "end_line": 1,
            "end_col": 18,
        },
    }
    monkeypatch.setattr(
        "tools.repoctl.graph_typescript_provider._find_compiler",
        lambda _repo, _entries: (compiler, "test"),
    )
    monkeypatch.setattr(
        "tools.repoctl.graph_typescript_provider.shutil.which",
        lambda command: "/usr/bin/node" if command == "node" else None,
    )
    monkeypatch.setattr(
        "tools.repoctl.graph_typescript_provider.subprocess.run",
        lambda *_args, **_kwargs: SimpleNamespace(
            returncode=0,
            stdout=json.dumps(
                {
                    "ok": True,
                    "provider": "typescript_compiler",
                    "analyzed_paths": ["src/app.ts"],
                    "failed_paths": [],
                    "symbols": [symbol],
                    "calls": [
                        {
                            "caller_provider_symbol_id": "src/app.ts:value",
                            "callee_provider_symbol_id": "src/app.ts:value",
                            "language": "typescript",
                            "scope": "network_magic",
                            "anchor": symbol["anchor"],
                        }
                    ],
                }
            ),
            stderr="",
        ),
    )

    result = build_typescript_semantics(
        root=tmp_path,
        target=RepoTarget(
            id="main",
            root_path=repo,
            display_path="repos",
            identity_source="reserved",
        ),
        entries=[entry],
    )

    assert result.symbol_analyzed_paths == ()
    assert result.symbol_failed_paths == ("src/app.ts",)
    assert [failure.code for failure in result.failures] == [
        "typescript_provider_invalid_output"
    ]


def test_graph_resolves_same_file_python_calls(tmp_path: Path, monkeypatch, capsys) -> None:
    write_workspace(tmp_path)
    repo = tmp_path / "repos"
    init_repo(repo)
    (repo / "auth").mkdir()
    (repo / "auth/flow.py").write_text(
        'def validate_token(token: str) -> bool:\n    return token == "ok"\n\n\ncheck_token = validate_token\n\n\ndef login(token: str) -> str:\n    if check_token(token):\n        return "ok"\n    return "denied"\n',
        encoding="utf-8",
    )
    monkeypatch.setenv("REPOCTL_WORKSPACE_ROOT", str(tmp_path))

    assert main(["graph", "build", "--full", "--json"]) == 0

    snapshot = _snapshot(json.loads(capsys.readouterr().out))
    validate_id = symbol_id("main", "python_ast", "python_ast:auth/flow.py:validate_token:function:1:0:2:24")
    login_id = symbol_id("main", "python_ast", "python_ast:auth/flow.py:login:function:8:0:11:19")
    assert "same_file_calls" in snapshot["capabilities"]
    assert any(source["kind"] == "python_ast_calls" and source["assertion"] == "resolved" for source in snapshot["sources"])
    assert any(edge["kind"] == "CALLS" and edge["from"] == login_id and edge["to"] == validate_id and edge["facts"]["scope"] == "same_file" for edge in snapshot["edges"])


def test_graph_resolves_same_class_python_method_calls(tmp_path: Path, monkeypatch, capsys) -> None:
    write_workspace(tmp_path)
    repo = tmp_path / "repos"
    init_repo(repo)
    (repo / "auth").mkdir()
    (repo / "auth/method_flow.py").write_text(
        'class TokenFlow:\n    def validate(self, token: str) -> bool:\n        return token == "ok"\n\n    def login(self, token: str) -> str:\n        if self.validate(token):\n            return "ok"\n        return "denied"\n',
        encoding="utf-8",
    )
    monkeypatch.setenv("REPOCTL_WORKSPACE_ROOT", str(tmp_path))

    assert main(["graph", "build", "--full", "--json"]) == 0

    snapshot = _snapshot(json.loads(capsys.readouterr().out))
    validate_id = symbol_id("main", "python_ast", "python_ast:auth/method_flow.py:TokenFlow.validate:method:2:4:3:28")
    login_id = symbol_id("main", "python_ast", "python_ast:auth/method_flow.py:TokenFlow.login:method:5:4:8:23")
    assert any(edge["kind"] == "CALLS" and edge["from"] == login_id and edge["to"] == validate_id and edge["facts"]["scope"] == "same_file" for edge in snapshot["edges"])


def test_graph_resolves_cross_file_python_imported_function_calls(tmp_path: Path, monkeypatch, capsys) -> None:
    write_workspace(tmp_path)
    repo = tmp_path / "repos"
    init_repo(repo)
    (repo / "services").mkdir()
    (repo / "handlers").mkdir()
    (repo / "p_audit").mkdir()
    (repo / "services/token_service.py").write_text(
        "def issue_token(user_id: str) -> str:\n"
        "    return f'token:{user_id}'\n\n"
        "class TokenIssuer:\n"
        "    pass\n",
        encoding="utf-8",
    )
    (repo / "handlers/cross_login.py").write_text(
        "from services.token_service import issue_token\n\n\ndef login(user_id: str) -> str:\n    return issue_token(user_id)\n",
        encoding="utf-8",
    )
    (repo / "services/conditional.py").write_text(
        "if False:\n"
        "    def hidden():\n"
        "        return 1\n",
        encoding="utf-8",
    )
    (repo / "handlers/conditional_direct.py").write_text(
        "from services.conditional import hidden\n\n"
        "def call_hidden():\n"
        "    return hidden()\n",
        encoding="utf-8",
    )
    (repo / "handlers/conditional_qualified.py").write_text(
        "import services.conditional as conditional\n\n"
        "def call_hidden():\n"
        "    return conditional.hidden()\n",
        encoding="utf-8",
    )
    (repo / "handlers/conditional_import_direct.py").write_text(
        "if False:\n"
        "    from services.token_service import issue_token\n\n"
        "def login(user_id: str) -> str:\n"
        "    return issue_token(user_id)\n",
        encoding="utf-8",
    )
    (repo / "handlers/conditional_import_qualified.py").write_text(
        "if False:\n"
        "    import services.token_service as tokens\n\n"
        "def login(user_id: str) -> str:\n"
        "    return tokens.issue_token(user_id)\n",
        encoding="utf-8",
    )
    (repo / "handlers/conditional_module_alias.py").write_text(
        "import services.token_service as tokens\n"
        "if False:\n"
        "    selected_tokens = tokens\n\n"
        "def login(user_id: str) -> str:\n"
        "    return selected_tokens.issue_token(user_id)\n",
        encoding="utf-8",
    )
    (repo / "handlers/deleted_import_direct.py").write_text(
        "from services.token_service import issue_token\n"
        "del issue_token\n\n"
        "def login(user_id: str) -> str:\n"
        "    return issue_token(user_id)\n",
        encoding="utf-8",
    )
    (repo / "handlers/deleted_import_qualified.py").write_text(
        "import services.token_service as tokens\n"
        "del tokens\n\n"
        "def login(user_id: str) -> str:\n"
        "    return tokens.issue_token(user_id)\n",
        encoding="utf-8",
    )
    (repo / "handlers/dotted_import_without_alias.py").write_text(
        "import services.token_service\n\n"
        "def login(user_id: str) -> str:\n"
        "    return services.issue_token(user_id)\n",
        encoding="utf-8",
    )
    (repo / "handlers/cross_factory.py").write_text(
        "from services.token_service import TokenIssuer\n\n\n"
        "def build() -> TokenIssuer:\n"
        "    return TokenIssuer()\n",
        encoding="utf-8",
    )
    (repo / "p_audit/__init__.py").write_text("", encoding="utf-8")
    (repo / "p_audit/sub.py").write_text("def sub():\n    return 'function'\n", encoding="utf-8")
    (repo / "handlers/submodule_call.py").write_text(
        "from p_audit import sub\n\n\n"
        "def caller():\n"
        "    return sub()\n",
        encoding="utf-8",
    )
    monkeypatch.setenv("REPOCTL_WORKSPACE_ROOT", str(tmp_path))

    assert main(["graph", "build", "--full", "--json"]) == 0

    snapshot = _snapshot(json.loads(capsys.readouterr().out))
    issue_id = symbol_id("main", "python_ast", "python_ast:services/token_service.py:issue_token:function:1:0:2:29")
    issuer_id = symbol_id("main", "python_ast", "python_ast:services/token_service.py:TokenIssuer:class:4:0:5:8")
    login_id = symbol_id("main", "python_ast", "python_ast:handlers/cross_login.py:login:function:4:0:5:31")
    build_id = symbol_id("main", "python_ast", "python_ast:handlers/cross_factory.py:build:function:4:0:5:24")
    sub_id = symbol_id("main", "python_ast", "python_ast:p_audit/sub.py:sub:function:1:0:2:21")
    submodule_caller_id = symbol_id("main", "python_ast", "python_ast:handlers/submodule_call.py:caller:function:4:0:5:16")
    assert "cross_file_import_calls" in snapshot["capabilities"]
    assert any(edge["kind"] == "IMPORTS_FILE" and edge["from"] == file_id("main", "handlers/cross_login.py") and edge["to"] == file_id("main", "services/token_service.py") for edge in snapshot["edges"])
    assert any(edge["kind"] == "CALLS" and edge["from"] == login_id and edge["to"] == issue_id and edge["facts"]["scope"] == "cross_file_import" for edge in snapshot["edges"])
    assert any(edge["kind"] == "CALLS" and edge["from"] == build_id and edge["to"] == issuer_id and edge["facts"]["scope"] == "cross_file_import" for edge in snapshot["edges"])
    assert not any(edge["kind"] == "CALLS" and edge["from"] == submodule_caller_id and edge["to"] == sub_id for edge in snapshot["edges"])
    assert {
        edge["from"]
        for edge in snapshot["edges"]
        if edge["kind"] == "CALLS" and edge["to"] == issue_id
    } == {login_id}
    hidden_ids = {
        node["id"]
        for node in snapshot["nodes"]
        if node["kind"] == "symbol" and node["facts"]["provider"]["qualified_name"] == "hidden"
    }
    assert hidden_ids
    assert not any(edge["kind"] == "CALLS" and edge["to"] in hidden_ids for edge in snapshot["edges"])


def test_graph_resolves_python_module_qualified_calls_without_overstating_completeness(tmp_path: Path, monkeypatch, capsys) -> None:
    write_workspace(tmp_path)
    repo = tmp_path / "repos"
    init_repo(repo)
    (repo / "services").mkdir()
    (repo / "handlers").mkdir()
    (repo / "services/token_service.py").write_text(
        "def issue_token(user_id: str) -> str:\n    return f'token:{user_id}'\n",
        encoding="utf-8",
    )
    (repo / "handlers/cross_login.py").write_text(
        "import services.token_service as tokens\n\n\ndef login(user_id: str) -> str:\n    return tokens.issue_token(user_id)\n",
        encoding="utf-8",
    )
    monkeypatch.setenv("REPOCTL_WORKSPACE_ROOT", str(tmp_path))

    assert main(["graph", "build", "--full", "--json"]) == 0

    snapshot = _snapshot(json.loads(capsys.readouterr().out))
    issue_id = symbol_id("main", "python_ast", "python_ast:services/token_service.py:issue_token:function:1:0:2:29")
    login_id = symbol_id("main", "python_ast", "python_ast:handlers/cross_login.py:login:function:4:0:5:38")
    assert any(edge["kind"] == "CALLS" and edge["from"] == login_id and edge["to"] == issue_id for edge in snapshot["edges"])
    assert snapshot["completeness"]["capabilities"]["calls"] == "partial"
    assert snapshot["completeness"]["provider_coverage"]["calls"]["coverage_gaps"] == [
        "python_dynamic_call_targets_are_not_exhaustive"
    ]


def test_graph_resolves_python_callable_reexports(tmp_path: Path, monkeypatch, capsys) -> None:
    write_workspace(tmp_path)
    repo = tmp_path / "repos"
    init_repo(repo)
    (repo / "origin.py").write_text("def target():\n    return 1\n", encoding="utf-8")
    (repo / "reexport.py").write_text("from origin import target\n", encoding="utf-8")
    (repo / "aliased.py").write_text("from origin import target as public_target\n", encoding="utf-8")
    (repo / "wildpkg").mkdir()
    (repo / "wildpkg/__init__.py").write_text("from origin import target\nfrom .replacement import *\n", encoding="utf-8")
    (repo / "wildpkg/replacement.py").write_text("__all__ = ['target']\n\ndef target():\n    return 2\n", encoding="utf-8")
    (repo / "consumer.py").write_text(
        "from reexport import target\n"
        "import aliased\n\n"
        "import wildpkg\n\n"
        "def direct():\n"
        "    return target()\n\n"
        "def qualified():\n"
        "    return aliased.public_target()\n\n"
        "def wildcard_qualified():\n"
        "    return wildpkg.target()\n",
        encoding="utf-8",
    )
    monkeypatch.setenv("REPOCTL_WORKSPACE_ROOT", str(tmp_path))

    assert main(["graph", "build", "--full", "--json"]) == 0

    snapshot = _snapshot(json.loads(capsys.readouterr().out))
    names = {
        node["id"]: node["facts"]["provider"]["qualified_name"]
        for node in snapshot["nodes"]
        if node["kind"] == "symbol"
    }
    calls = {(names[edge["from"]], names[edge["to"]]) for edge in snapshot["edges"] if edge["kind"] == "CALLS"}
    assert {("direct", "target"), ("qualified", "target")} <= calls
    assert not any(caller == "wildcard_qualified" for caller, _callee in calls)


def test_graph_skips_shadowed_cross_file_python_imported_function_calls(tmp_path: Path, monkeypatch, capsys) -> None:
    write_workspace(tmp_path)
    repo = tmp_path / "repos"
    init_repo(repo)
    (repo / "services").mkdir()
    (repo / "handlers").mkdir()
    (repo / "services/token_service.py").write_text(
        "def issue_token(user_id: str) -> str:\n    return f'token:{user_id}'\n",
        encoding="utf-8",
    )
    (repo / "handlers/cross_login.py").write_text(
        "from services.token_service import issue_token\n\n\ndef login(issue_token) -> str:\n    return issue_token()\n",
        encoding="utf-8",
    )
    monkeypatch.setenv("REPOCTL_WORKSPACE_ROOT", str(tmp_path))

    assert main(["graph", "build", "--full", "--json"]) == 0

    snapshot = _snapshot(json.loads(capsys.readouterr().out))
    issue_id = symbol_id("main", "python_ast", "python_ast:services/token_service.py:issue_token:function:1:0:2:29")
    login_id = symbol_id("main", "python_ast", "python_ast:handlers/cross_login.py:login:function:4:0:5:24")
    assert not any(edge["kind"] == "CALLS" and edge["from"] == login_id and edge["to"] == issue_id for edge in snapshot["edges"])


def test_graph_python_calls_follow_lexical_scopes(tmp_path: Path, monkeypatch, capsys) -> None:
    write_workspace(tmp_path)
    repo = tmp_path / "repos"
    init_repo(repo)
    (repo / "scope.py").write_text(
        dedent("""\
        def target():
            return 1

        def other():
            return 2

        class Factory:
            pass

        def call_class():
            return Factory()

        class ClassComprehension:
            def target():
                return 9
            values = [target() for _ in (1,)]

        class EarlyClassSuite:
            value = later_class_target()

        def later_class_target():
            return 10

        f = target
        handler = target

        def call_alias():
            return f()

        def outer():
            def inner():
                return target()
            inner: object
            return inner()

        def shadowed(target):
            return target()

        def comprehension_shadow(values):
            return [target() for target in values]

        def comprehension_direct(values):
            return [target() for value in values]

        def call_before_alias():
            target()
            target = other

        def call_before_definition():
            inner()
            def inner():
                return 1

        def comprehension_assignment():
            [f := other for _ in ()]
            return f()

        def comprehension_assignment_target(box, values):
            return [box.items[0] for box.items[target()] in values]

        def pattern_assignment(value):
            match value:
                case {'handler': handler}:
                    pass
            return handler()

        def conditional_definition():
            if False:
                def hidden():
                    return 1
            return hidden()

        def deleted_target():
            return 3

        del deleted_target

        def call_deleted_target():
            return deleted_target()

        early_alias = later_target

        def later_target():
            return 4

        def call_early_alias():
            return early_alias()

        def replace_target(function):
            return other

        @replace_target
        def decorated_target():
            return 5

        def call_decorated_target():
            return decorated_target()

        def annotation_only():
            value: target()

        def annotated_unbound():
            target: object
            return target()

        def annotation_target(items):
            items[target()]: int

        def generator_lazy():
            return (target() for _ in (1,))

        def generator_iterable():
            return (value for value in target())

        def recursive(value):
            if value:
                return recursive(value - 1)
            return 0

        def outer_default():
            def inner(value=target()):
                return value
            return inner

        def outer_self_default():
            def inner(value=inner()):
                return value
            return inner

        def outer_lambda_default():
            handler = lambda value=target(): value
            return handler

        def walrus_definition():
            def local_target():
                return 11
            def local_other():
                return 12
            def install(value=(local_target := local_other)):
                return value
            return local_target()

        def walrus_comprehension():
            def local_target():
                return 13
            def local_other():
                return 14
            [(local_target := local_other) for _ in (1,)]
            return local_target()

        def install_global():
            global installed_target
            def installed_target():
                return 6

        def call_installed_target():
            return installed_target()

        def nonlocal_rebinding():
            def installer():
                nonlocal selected
                def selected():
                    return 7

            def selected():
                return 8

            installer()
            return selected()

        class ClassGlobalBindings:
            global installed_alias, installed_import, installed_function
            installed_alias = target
            from dependency import remote_target as installed_import
            def installed_function():
                return 15

            installed_value = installed_alias()

        def call_class_global_alias():
            return installed_alias()

        def call_class_global_import():
            return installed_import()

        def call_class_global_function():
            return installed_function()

        def class_nonlocal_rebinding():
            def selected():
                return 20
            class Installer:
                nonlocal selected
                def selected():
                    return 21
                value = selected()
            return Installer.value

        class FutureClassLocal:
            value = target()
            target = other

        def outer_previous_default():
            def selected():
                return 16
            def selected(value=selected()):
                return value
            return selected

        class ClassTimeline:
            def selected():
                return 17
            value = selected()
            def selected():
                return 18

        class StaticCaller:
            def target(self):
                return 19
            @staticmethod
            def caller(self):
                return self.target()

        annotated_alias: object = target
        annotated_alias: object

        def call_annotated_alias():
            return annotated_alias()

        def decorator_factory():
            return lambda function: function

        def direct_decorator(value):
            return value

        def outer_direct_decorator():
            @direct_decorator
            def inner():
                return 1
            return inner

        def outer_class_decorator():
            @direct_decorator
            class Inner:
                pass
            return Inner

        def outer_class_suite():
            class Inner:
                value = target()
            return Inner

        def outer_decorator():
            @decorator_factory()
            def inner():
                return 1
            return inner()

        class Flow:
            def target(self):
                return 1

            def outer(self):
                def closure():
                    return self.target()
                def shadowed(self):
                    return self.target()
                return closure()

        class NamedReceiver:
            def target(instance):
                return 1
            def caller(instance):
                return instance.target()

        class NonReceiverSelf:
            def target(receiver):
                return 1
            def caller(receiver, self):
                return self.target()

        class WrappedStatic:
            def target(instance):
                return 1
            def caller(receiver):
                return receiver.target()
            caller = staticmethod(caller)
        """),
        encoding="utf-8",
    )
    (repo / "conditional_method.py").write_text(
        dedent("""\
        class Service:
            if False:
                def hidden(self):
                    return 1

            def caller(self):
                return self.hidden()

        class DeletedService:
            def hidden(self):
                return 1

            del hidden

            def caller(self):
                return self.hidden()
        """),
        encoding="utf-8",
    )
    (repo / "dependency.py").write_text(dedent("""\
        def remote_target():
            return 1
        """), encoding="utf-8")
    (repo / "local_import.py").write_text(
        dedent("""\
        def call_before_import():
            remote_target()
            from dependency import remote_target
        """),
        encoding="utf-8",
    )
    monkeypatch.setenv("REPOCTL_WORKSPACE_ROOT", str(tmp_path))

    assert main(["graph", "build", "--full", "--json"]) == 0

    snapshot = _snapshot(json.loads(capsys.readouterr().out))
    names = {
        node["id"]: node["facts"]["provider"]["qualified_name"]
        for node in snapshot["nodes"]
        if node["kind"] == "symbol"
    }
    calls = {(names[edge["from"]], names[edge["to"]]) for edge in snapshot["edges"] if edge["kind"] == "CALLS"}
    assert calls == {
        ("Flow.outer", "Flow.outer.closure"),
        ("Flow.outer.closure", "Flow.target"),
        ("NamedReceiver.caller", "NamedReceiver.target"),
        ("ClassComprehension", "target"),
        ("annotation_target", "target"),
        ("call_alias", "target"),
        ("call_annotated_alias", "target"),
        ("call_class_global_alias", "target"),
        ("call_class_global_function", "ClassGlobalBindings.installed_function"),
        ("call_class_global_import", "remote_target"),
        ("call_class", "Factory"),
        ("ClassGlobalBindings", "target"),
        ("class_nonlocal_rebinding.Installer", "class_nonlocal_rebinding.Installer.selected"),
        ("comprehension_direct", "target"),
        ("comprehension_assignment_target", "target"),
        ("generator_iterable", "target"),
        ("generator_lazy", "target"),
        ("FutureClassLocal", "target"),
        ("ClassTimeline", "ClassTimeline.selected"),
        ("nonlocal_rebinding", "nonlocal_rebinding.installer"),
        ("outer_class_decorator", "direct_decorator"),
        ("outer_class_suite.Inner", "target"),
        ("outer_decorator", "decorator_factory"),
        ("outer_direct_decorator", "direct_decorator"),
        ("outer_default", "target"),
        ("outer_lambda_default", "target"),
        ("outer_previous_default", "outer_previous_default.selected"),
        ("outer", "outer.inner"),
        ("outer.inner", "target"),
        ("recursive", "recursive"),
    }


def test_graph_query_symbol_callers_and_callees(tmp_path: Path, monkeypatch, capsys) -> None:
    write_workspace(tmp_path)
    repo = tmp_path / "repos"
    init_repo(repo)
    (repo / "auth").mkdir()
    callers = "\n\n".join(
        f"def caller_{index:02d}(token: str) -> bool:\n    return validate_token(token)"
        for index in range(10)
    )
    (repo / "auth/flow.py").write_text(
        f'def validate_token(token: str) -> bool:\n    return token == "ok"\n\n\n{callers}\n',
        encoding="utf-8",
    )
    _materialize(tmp_path)
    monkeypatch.setenv("REPOCTL_WORKSPACE_ROOT", str(tmp_path))

    assert main(["graph", "query", "--symbol", "validate_token", "--json"]) == 0
    symbol_result = json.loads(capsys.readouterr().out)["data"]["result"]
    assert symbol_result["query"] == {"type": "symbol", "symbol": "validate_token"}
    assert symbol_result["matches"][0]["qualified_name"] == "validate_token"
    assert symbol_result["matches"][0]["path"] == "auth/flow.py"
    assert symbol_result["paths"][0]["edge"] == "CALLS"
    assert any(path["edge"] == "CALLS" for path in symbol_result["paths"])
    assert main(["graph", "query", "--callers-of", "validate_token", "--in-file", "auth/flow.py", "--json"]) == 0
    callers_result = json.loads(capsys.readouterr().out)["data"]["result"]
    assert len(callers_result["paths"]) == 10
    assert {path["from"]["qualified_name"] for path in callers_result["paths"]} == {f"caller_{index:02d}" for index in range(10)}
    for path in callers_result["paths"]:
        assert path["edge"] == "CALLS"
        assert path["from"]["path"] == path["to"]["path"] == "auth/flow.py"
        assert path["source"]["provider"] == "python_ast"

    assert main(["graph", "query", "--callees-of", "caller_00", "--in-file", "auth/flow.py", "--json"]) == 0
    callees_result = json.loads(capsys.readouterr().out)["data"]["result"]
    assert any(path["edge"] == "CALLS" and path["from"]["qualified_name"] == "caller_00" and path["to"]["qualified_name"] == "validate_token" for path in callees_result["paths"])

    assert main(["graph", "query", "--callers-of", "caller_00", "--in-file", "auth/flow.py", "--json"]) == 0
    leaf_callers = json.loads(capsys.readouterr().out)["data"]
    assert leaf_callers["query_status"] == "found"
    assert leaf_callers["result"]["matches"][0]["qualified_name"] == "caller_00"
    assert leaf_callers["result"]["paths"] == []


def test_graph_query_symbol_ambiguity_fails_closed(tmp_path: Path, monkeypatch, capsys) -> None:
    write_workspace(tmp_path)
    repo = tmp_path / "repos"
    init_repo(repo)
    (repo / "web").mkdir()
    (repo / "api").mkdir()
    (repo / "web/auth.py").write_text("def login():\n    return 'web'\n", encoding="utf-8")
    (repo / "api/auth.py").write_text("def login():\n    return 'api'\n", encoding="utf-8")
    _materialize(tmp_path)
    monkeypatch.setenv("REPOCTL_WORKSPACE_ROOT", str(tmp_path))

    assert main(["graph", "query", "--symbol", "login", "--json"]) == 1

    payload = json.loads(capsys.readouterr().out)
    assert payload["problems"][0]["code"] == "graph_query_ambiguous_symbol"
    result = payload["data"]["result"]
    assert {match["path"] for match in result["matches"]} == {"api/auth.py", "web/auth.py"}

    assert main(["graph", "query", "--symbol", "login", "--in-file", "api/auth.py", "--json"]) == 0
    narrowed = json.loads(capsys.readouterr().out)["data"]["result"]
    assert narrowed["matches"][0]["path"] == "api/auth.py"


def test_graph_query_impact_file_uses_import_and_call_edges(tmp_path: Path, monkeypatch, capsys) -> None:
    write_workspace(tmp_path)
    repo = tmp_path / "repos"
    init_repo(repo)
    (repo / "services").mkdir()
    (repo / "handlers").mkdir()
    (repo / "services/token_service.py").write_text("def issue_token(user_id: str) -> str:\n    return f'token:{user_id}'\n", encoding="utf-8")
    (repo / "handlers/login.py").write_text(
        "from services.token_service import issue_token\n\n\ndef login(user_id: str) -> str:\n    return issue_token(user_id)\n",
        encoding="utf-8",
    )
    _materialize(tmp_path)
    monkeypatch.setenv("REPOCTL_WORKSPACE_ROOT", str(tmp_path))

    assert main(["graph", "query", "--impact-file", "services/token_service.py", "--depth", "2", "--json"]) == 0

    result = json.loads(capsys.readouterr().out)["data"]["result"]
    assert result["query"] == {"type": "impact_file", "path": "services/token_service.py", "depth": 2}
    assert any(path["edge"] == "IMPORTS_FILE" and path["from"]["path"] == "handlers/login.py" for path in result["paths"])
    assert any(path["edge"] == "CALLS" and path["from"]["qualified_name"] == "login" and path["to"]["qualified_name"] == "issue_token" for path in result["paths"])
    assert not any(path["edge"] in {"DEFINES", "ANCHORS"} for path in result["paths"])
    assert "edge_counts" not in result
    assert "display" not in result
    path_edges = [
        (path["edge"], json.dumps(path["from"], sort_keys=True), json.dumps(path["to"], sort_keys=True))
        for path in result["paths"]
    ]
    assert len(path_edges) == len(set(path_edges))


def test_graph_query_js_ts_impact_is_file_level(tmp_path: Path, monkeypatch, capsys) -> None:
    write_workspace(tmp_path)
    repo = tmp_path / "repos"
    init_repo(repo)
    (repo / "frontend/src/api").mkdir(parents=True)
    (repo / "frontend/src/client.ts").write_text("import { issueToken } from './api/tokens';\nexport const login = () => issueToken();\n", encoding="utf-8")
    (repo / "frontend/src/api/tokens.ts").write_text("export const issueToken = () => 'token';\n", encoding="utf-8")
    _materialize(tmp_path)
    monkeypatch.setenv("REPOCTL_WORKSPACE_ROOT", str(tmp_path))

    assert main(["graph", "query", "--impact-file", "frontend/src/api/tokens.ts", "--json"]) == 0

    result = json.loads(capsys.readouterr().out)["data"]["result"]
    assert any(path["edge"] == "IMPORTS_FILE" and path["from"]["path"] == "frontend/src/client.ts" for path in result["paths"])
    assert not any(path["edge"] == "CALLS" for path in result["paths"])


def test_graph_follows_typescript_barrel_calls_inside_anonymous_callbacks(
    tmp_path: Path,
    monkeypatch,
    capsys,
) -> None:
    write_workspace(tmp_path)
    repo = tmp_path / "repos"
    init_repo(repo)
    (repo / "src").mkdir()
    (repo / "test").mkdir()
    (repo / "tsconfig.json").write_text(
        json.dumps(
            {
                "compilerOptions": {
                    "target": "ES2022",
                    "module": "ESNext",
                    "moduleResolution": "Bundler",
                    "strict": True,
                },
                "include": ["src/**/*.ts", "test/**/*.ts"],
            }
        ),
        encoding="utf-8",
    )
    (repo / "src/projections.ts").write_text(
        "export function applyEvents(): string {\n"
        "  return 'atomic event batch projection invalid rollback no partial state';\n"
        "}\n\n"
        "export function loadProjection(): string {\n"
        "  return 'stored projection';\n"
        "}\n",
        encoding="utf-8",
    )
    (repo / "src/index.ts").write_text(
        'export { applyEvents, loadProjection } from "./projections";\n',
        encoding="utf-8",
    )
    (repo / "test/replay-envelope.test.ts").write_text(
        'import { applyEvents } from "../src";\n\n'
        "function register(callback: () => void): void { callback(); }\n"
        "function expectFailure(callback: () => unknown): void { callback(); }\n\n"
        "register(() => {\n"
        "  expectFailure(() => applyEvents());\n"
        "});\n",
        encoding="utf-8",
    )
    (repo / "test/sqlite-persistence.test.ts").write_text(
        'import { loadProjection } from "../src";\n\n'
        "const competingLexicalEvidence = "
        "'atomic event batch projection invalid rollback no partial state '.repeat(3);\n"
        "void competingLexicalEvidence;\n"
        "loadProjection();\n",
        encoding="utf-8",
    )
    monkeypatch.setenv("REPOCTL_WORKSPACE_ROOT", str(tmp_path))

    assert main(["graph", "build", "--full", "--json"]) == 0

    snapshot = _snapshot(json.loads(capsys.readouterr().out))
    direct_test_edges = [
        edge
        for edge in snapshot["edges"]
        if edge["kind"] == "TESTS_FILE"
        and edge["from"] == file_id("main", "test/replay-envelope.test.ts")
        and edge["to"] == file_id("main", "src/projections.ts")
    ]
    assert len(direct_test_edges) == 1
    assert direct_test_edges[0]["source"] == "typescript_compiler"
    assert direct_test_edges[0]["facts"]["evidence_type"] == "direct_test_call"


def test_graph_file_query_returns_direct_test_relation(tmp_path: Path, monkeypatch, capsys) -> None:
    write_workspace(tmp_path)
    repo = tmp_path / "repos"
    init_repo(repo)
    (repo / "tests").mkdir()
    (repo / "auth.py").write_text(
        "def validate_token(token: str) -> bool:\n    return token == 'ok'\n",
        encoding="utf-8",
    )
    (repo / "tests/test_auth.py").write_text(
        "from auth import validate_token\n\n\ndef test_validate_token() -> None:\n    assert validate_token('ok')\n",
        encoding="utf-8",
    )
    (repo / "renewal_test.py").write_text(
        "from auth import validate_token\n\ndef test_renewal():\n    assert validate_token('ok')\n",
        encoding="utf-8",
    )
    (repo / "pixel_hit_test.py").write_text(
        "from auth import validate_token\n\ndef inspect_pixel(token):\n    return validate_token(token)\n",
        encoding="utf-8",
    )
    _materialize(tmp_path)
    monkeypatch.setenv("REPOCTL_WORKSPACE_ROOT", str(tmp_path))

    assert main(["graph", "query", "--file", "repos/auth.py", "--json"]) == 0
    graph_result = json.loads(capsys.readouterr().out)["data"]["result"]
    test_edges = {path["from"]["path"]: path for path in graph_result["paths"] if path["edge"] == "TESTS_FILE"}
    direct_test = test_edges["tests/test_auth.py"]
    assert direct_test["to"]["path"] == "auth.py"
    assert direct_test["source"]["facts"]["evidence_type"] == "direct_test_import"
    assert direct_test["source"]["assertion"] == "resolved"
    assert test_edges["renewal_test.py"]["source"]["assertion"] == "resolved"
    weak = test_edges["pixel_hit_test.py"]["source"]
    assert weak["assertion"] == "candidate" and weak["facts"]["test_role_evidence"] == "filename_pattern"
    assert any(path["edge"] == "IMPORTS_FILE" and path["from"]["path"] == "pixel_hit_test.py"
               and path["source"]["assertion"] == "resolved" for path in graph_result["paths"])

    assert main(["graph", "workflow", "--symbol", "validate_token", "--in-file", "auth.py", "--json"]) == 0
    stages = json.loads(capsys.readouterr().out)["data"]["result"]["stages"]
    assert {test["path"]: test["relation"] for test in stages["tests"]} == {
        "pixel_hit_test.py": "candidate", "renewal_test.py": "resolved", "tests/test_auth.py": "resolved",
    }
    assert any(item["path"] == "pixel_hit_test.py" and item["relation"] == "resolved"
               for item in stages["callers_or_dependents"])
