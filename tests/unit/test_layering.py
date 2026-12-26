"""The parsers, scenario vocabulary and reconciliation never depend on the application workflow.

The application layer loads and runs a scenario with the parsers, so a dependency from the
parsers back to it would invert the layering. The analyst sits above the application and the
reports: only the command line may import it, and it reaches no network library. Both checks
follow imports transitively: the static one reads every import statement, including those
inside functions and behind TYPE_CHECKING, and the runtime one imports the lower layers in a
fresh interpreter.

The package needs nothing beyond the standard library. Only the agent package may import the
optional agent dependencies, and only the Bedrock adapter may import the AWS libraries, which
are its only network libraries. Only the command line and the adapter import the agent, only
the command line imports a provider, inside the command that needs it, and importing
everything else loads none of the optional packages. The Bedrock configuration is checked
with the standard library alone, so a bad configuration is refused without them.

The terminal presentation in `ui` sits beside the command line. It alone may import Rich,
the optional `ui` dependency, and only its layout modules do so at import time: the package
itself and its labels import Rich only inside the function that decides to use it, so
importing the command line or `ui` loads no Rich. It may read the analyst's plain modules,
its rendering views among them, but never the agent or a provider.

Registration in `ingestion` stands apart from the rest. It imports only the standard library,
the stable identity in `normalization.identity` and the source declarations in
`scenario.declarations`, reaches no network library, and loads no socket when imported: its
storage and object reads come through protocols that tests fill with in-memory stand-ins.
Nothing else in the package imports it, except `storage`, the Lambda entry points and
`processing`.

Batch processing in `processing` judges registrations; it never registers. It imports only
the standard library, `ingestion` and the CUR delivery parser, whose manifest reader it
shares. It reaches no higher layer and no network library, apart from the text-only
`urllib.parse` that the parsers package brings, loads no socket when imported, and nothing
else in the package imports it.

The AWS adapters in `storage` implement those protocols for S3 and DynamoDB. They import
only `ingestion` and the standard library, and reach their clients through the methods
they call; `storage.clients` alone builds the boto3 clients and may import the optional
`aws` dependencies. Nothing else in the package imports `storage`, except the Lambda entry
points, and importing every other module of it loads no socket and no AWS library.

The Lambda entry points in `entrypoints` wire registration to the adapters. They import
only `ingestion`, `storage` and the standard library, import `storage.clients` only inside
the function that builds the clients, so importing them loads no AWS library, and nothing
in the package imports them.
"""

import ast
import subprocess
import sys
from pathlib import Path

import ai_cost_intelligence

PACKAGE = "ai_cost_intelligence"
SOURCE = Path(ai_cost_intelligence.__file__).parent

LOWER_LAYERS = ("normalization", "scenario", "reconciliation")
HIGHER_LAYERS = ("application", "reporting", "analyst", "cli")
NETWORK_MODULES = frozenset(
    [
        "socket",
        "ssl",
        "http",
        "urllib",
        "requests",
        "httpx",
        "aiohttp",
        "ftplib",
        "smtplib",
        "imaplib",
        "poplib",
        "telnetlib",
        "xmlrpc",
        "asyncio",
        "websockets",
        "anthropic",
        "boto3",
        "botocore",
    ]
)


AGENT = "analyst/agent"
AGENT_LIBRARIES = frozenset(["langgraph", "langchain_core", "langsmith", "ormsgpack", "pydantic"])
PROVIDERS = "analyst/providers"
BEDROCK_ADAPTER = "analyst/providers/bedrock.py"
BEDROCK_LIBRARIES = frozenset(["langchain_aws", "boto3", "botocore"])
BEDROCK_NETWORK = frozenset(["boto3", "botocore"])
UI = "ui"
UI_LIBRARIES = frozenset(["rich"])
UI_LAYOUT = ("ui/_layout.py", "ui/summary.py", "ui/conversation.py")
"""The ui modules that import Rich when they are imported."""
STORAGE = "storage"
STORAGE_CLIENTS = "storage/clients.py"
AWS_LIBRARIES = frozenset(["boto3", "botocore"])
INGESTION = "ingestion"
ENTRYPOINTS = "entrypoints"
INGESTION_DEPENDENCIES = frozenset(
    [f"{PACKAGE}.normalization.identity", f"{PACKAGE}.scenario.declarations"]
)
"""The modules outside `ingestion` that it may import, besides their enclosing packages."""
PROCESSING = "processing"
PROCESSING_DEPENDENCIES = frozenset([f"{PACKAGE}.normalization.parsers.cur_delivery"])
"""The modules outside `processing` and `ingestion` that it may import, besides their
enclosing packages."""
TEXT_ONLY_MODULES = frozenset(["urllib.parse"])
"""Modules of a network package that only split and quote text. Importing the CUR delivery
parser runs the parsers package, whose LiteLLM payload parser reads URLs with one."""


def _third_party(path: Path) -> list[str]:
    """The top-level names of every module the file imports from outside the package."""
    names = []
    for node in ast.walk(ast.parse(path.read_text("utf-8"), filename=str(path))):
        if isinstance(node, ast.Import):
            names += [alias.name.split(".")[0] for alias in node.names]
        elif isinstance(node, ast.ImportFrom) and not node.level and node.module:
            names.append(node.module.split(".")[0])
    return [n for n in names if n not in sys.stdlib_module_names and n != PACKAGE]


def _in_agent(path: Path) -> bool:
    return path.relative_to(SOURCE).as_posix().startswith(AGENT + "/")


def _is_adapter(path: Path) -> bool:
    return path.relative_to(SOURCE).as_posix() == BEDROCK_ADAPTER


def _in_ui(path: Path) -> bool:
    return path.relative_to(SOURCE).as_posix().startswith(UI + "/")


def _is_layout(path: Path) -> bool:
    return path.relative_to(SOURCE).as_posix() in UI_LAYOUT


def _is_storage_clients(path: Path) -> bool:
    return path.relative_to(SOURCE).as_posix() == STORAGE_CLIENTS


def _allowed(path: Path) -> frozenset[str]:
    """The optional packages a module may import."""
    if _in_agent(path):
        return AGENT_LIBRARIES
    if _is_adapter(path):
        return AGENT_LIBRARIES | BEDROCK_LIBRARIES
    if _in_ui(path):
        return UI_LIBRARIES
    if _is_storage_clients(path):
        return AWS_LIBRARIES
    return frozenset()


def _module_path(module: str) -> Path | None:
    relative = Path(*module.split(".")[1:])
    for candidate in (SOURCE / relative / "__init__.py", SOURCE / relative.with_suffix(".py")):
        if candidate.is_file():
            return candidate
    return None


def _module_name(path: Path) -> str:
    parts = path.relative_to(SOURCE).with_suffix("").parts
    if parts[-1] == "__init__":
        parts = parts[:-1]
    return ".".join((PACKAGE, *parts))


def _imports(module: str, path: Path) -> set[str]:
    """Every package module the file imports, with each enclosing package it initializes."""
    package = module if path.name == "__init__.py" else module.rpartition(".")[0]
    found: set[str] = set()
    for node in ast.walk(ast.parse(path.read_text("utf-8"), filename=str(path))):
        names: list[str] = []
        if isinstance(node, ast.Import):
            names = [alias.name for alias in node.names]
        elif isinstance(node, ast.ImportFrom):
            base = node.module or ""
            if node.level:
                anchor = package.split(".")[: len(package.split(".")) - (node.level - 1)]
                base = ".".join([*anchor, base] if base else anchor)
            names = [base, *(f"{base}.{alias.name}" for alias in node.names)]
        for name in names:
            parts = name.split(".")
            if parts[0] != PACKAGE:
                continue
            for end in range(2, len(parts) + 1):
                prefix = ".".join(parts[:end])
                if _module_path(prefix) is not None:
                    found.add(prefix)
    return found


def _reachable(start: set[str]) -> dict[str, str]:
    """Every module reachable from `start`, mapped to the module that first imported it."""
    reached = {name: name for name in start}
    pending = list(start)
    while pending:
        module = pending.pop()
        path = _module_path(module)
        assert path is not None, module
        for imported in _imports(module, path):
            if imported not in reached:
                reached[imported] = module
                pending.append(imported)
    return reached


def _lower_layer_modules() -> set[str]:
    return {_module_name(path) for layer in LOWER_LAYERS for path in (SOURCE / layer).rglob("*.py")}


def _chain(reached: dict[str, str], module: str) -> str:
    chain = [module]
    while reached[chain[-1]] != chain[-1]:
        chain.append(reached[chain[-1]])
    return " <- ".join(chain)


def test_the_lower_layers_import_nothing_from_the_application_workflow() -> None:
    start = _lower_layer_modules()
    assert f"{PACKAGE}.normalization.parsers.cur" in start
    assert f"{PACKAGE}.scenario.declarations" in start

    reached = _reachable(start)
    forbidden = sorted(module for module in reached if module.split(".")[1] in HIGHER_LAYERS)
    assert not forbidden, "\n".join(_chain(reached, module) for module in forbidden)


def test_importing_the_lower_layers_loads_no_application_module() -> None:
    modules = sorted(_lower_layer_modules())
    script = "\n".join(
        [
            "import importlib, sys",
            *(f"importlib.import_module({name!r})" for name in modules),
            f"higher = {HIGHER_LAYERS!r}",
            "loaded = sorted(m for m in sys.modules",
            f"    if m.startswith({PACKAGE + '.'!r}) and m.split('.')[1] in higher)",
            "print('\\n'.join(loaded))",
        ]
    )
    result = subprocess.run(
        [sys.executable, "-c", script], capture_output=True, text=True, check=False
    )
    assert result.returncode == 0, result.stderr
    assert result.stdout.strip() == ""


def test_only_the_command_line_and_the_terminal_presentation_may_import_the_analyst() -> None:
    importers = sorted(
        f"{module} imports {imported}"
        for path in SOURCE.rglob("*.py")
        if (module := _module_name(path)).split(".")[1:2] not in (["analyst"], ["cli"], [UI])
        for imported in _imports(module, path)
        if imported.split(".")[1:2] == ["analyst"]
    )
    assert not importers, "\n".join(importers)


def test_the_terminal_presentation_reads_no_agent_or_provider() -> None:
    """`ui` lays out what the analyst's plain modules give it; it never drives a model."""
    found = sorted(
        f"{_module_name(path)} imports {imported}"
        for path in (SOURCE / UI).rglob("*.py")
        for imported in _imports(_module_name(path), path)
        if imported.startswith((f"{PACKAGE}.analyst.agent", f"{PACKAGE}.analyst.providers"))
    )
    assert not found, "\n".join(found)


def test_only_the_ui_layout_modules_import_rich_when_imported() -> None:
    """The package and its labels import Rich only inside functions, so deciding whether to
    use it, and importing the command line, never loads it."""
    found = []
    for path in sorted((SOURCE / UI).rglob("*.py")):
        if _is_layout(path):
            continue
        tree = ast.parse(path.read_text("utf-8"), filename=str(path))
        for node in tree.body:
            if isinstance(node, ast.Import):
                names = [alias.name for alias in node.names]
            elif isinstance(node, ast.ImportFrom) and not node.level and node.module:
                names = [node.module]
            else:
                continue
            found += [f"{path.name}: {n}" for n in names if n.split(".")[0] in UI_LIBRARIES]
    assert not found, "\n".join(found)
    assert set(_third_party(SOURCE / "ui" / "summary.py")) == UI_LIBRARIES


def test_the_analyst_imports_no_network_library() -> None:
    found = []
    for path in sorted((SOURCE / "analyst").rglob("*.py")):
        for node in ast.walk(ast.parse(path.read_text("utf-8"), filename=str(path))):
            if isinstance(node, ast.Import):
                names = [alias.name for alias in node.names]
            elif isinstance(node, ast.ImportFrom) and not node.level and node.module:
                names = [node.module]
            else:
                continue
            allowed = BEDROCK_NETWORK if _is_adapter(path) else frozenset()
            found += [
                f"{path.name}: {n}"
                for n in names
                if n.split(".")[0] in NETWORK_MODULES and n.split(".")[0] not in allowed
            ]
    assert not found, "\n".join(found)


def test_the_plain_analyst_modules_use_only_the_standard_library() -> None:
    """Facts, tools, answers, limits, rendering, schemas, bounded JSON and the Bedrock
    configuration need no optional package."""
    plain = [
        *(SOURCE / "analyst").glob("*.py"),
        SOURCE / PROVIDERS / "__init__.py",
        SOURCE / PROVIDERS / "bedrock_config.py",
    ]
    assert SOURCE / "analyst" / "bounded_json.py" in plain
    found = []
    for path in sorted(plain):
        for node in ast.walk(ast.parse(path.read_text("utf-8"), filename=str(path))):
            if isinstance(node, ast.Import):
                names = [alias.name for alias in node.names]
            elif isinstance(node, ast.ImportFrom) and not node.level and node.module:
                names = [node.module]
            else:
                continue
            found += [
                f"{path.name}: {name}"
                for name in names
                if name.split(".")[0] not in sys.stdlib_module_names
                and name.split(".")[0] != "ai_cost_intelligence"
            ]
    assert not found, "\n".join(found)


def test_the_existing_commands_do_not_load_the_analyst() -> None:
    script = "\n".join(
        [
            "import sys",
            "from ai_cost_intelligence import cli",
            f"print('\\n'.join(m for m in sys.modules if m.startswith({PACKAGE + '.analyst'!r})))",
        ]
    )
    result = subprocess.run(
        [sys.executable, "-c", script], capture_output=True, text=True, check=False
    )
    assert result.returncode == 0, result.stderr
    assert result.stdout.strip() == ""


def test_only_the_agent_and_the_adapter_import_an_optional_package() -> None:
    found = [
        f"{path.relative_to(SOURCE)}: {name}"
        for path in sorted(SOURCE.rglob("*.py"))
        for name in _third_party(path)
        if name not in _allowed(path)
    ]
    assert not found, "\n".join(found)
    ui = {n for path in (SOURCE / UI).rglob("*.py") for n in _third_party(path)}
    assert ui == UI_LIBRARIES
    agent = {n for path in (SOURCE / AGENT).rglob("*.py") for n in _third_party(path)}
    assert agent == AGENT_LIBRARIES
    assert BEDROCK_LIBRARIES <= set(_third_party(SOURCE / BEDROCK_ADAPTER))
    assert set(_third_party(SOURCE / STORAGE_CLIENTS)) == AWS_LIBRARIES


def test_only_the_command_line_and_the_adapter_import_the_agent() -> None:
    importers = sorted(
        f"{_module_name(path)} imports {imported}"
        for path in SOURCE.rglob("*.py")
        if not _in_agent(path) and not _is_adapter(path) and _module_name(path) != f"{PACKAGE}.cli"
        for imported in _imports(_module_name(path), path)
        if imported.startswith(f"{PACKAGE}.analyst.agent")
    )
    assert not importers, "\n".join(importers)


def test_only_the_command_line_imports_a_provider() -> None:
    """The agent works with any chat model it is given and never reaches for a provider."""
    providers = f"{PACKAGE}.analyst.providers"
    importers = sorted(
        f"{module} imports {imported}"
        for path in SOURCE.rglob("*.py")
        if not (module := _module_name(path)).startswith(providers) and module != f"{PACKAGE}.cli"
        for imported in _imports(module, path)
        if imported.startswith(providers)
    )
    assert not importers, "\n".join(importers)


def test_the_command_line_imports_the_analyst_only_inside_functions() -> None:
    """Importing the command line loads no analyst module: `ask` imports them when it runs."""
    tree = ast.parse((SOURCE / "cli.py").read_text("utf-8"))
    top = [
        node.module if isinstance(node, ast.ImportFrom) else alias.name
        for node in tree.body
        if isinstance(node, ast.Import | ast.ImportFrom)
        for alias in ([None] if isinstance(node, ast.ImportFrom) else node.names)
    ]
    assert not [name for name in top if name and name.startswith(f"{PACKAGE}.analyst")]


def test_importing_everything_but_the_sdk_modules_and_ui_layout_loads_no_optional_package() -> None:
    modules = sorted(
        _module_name(path)
        for path in SOURCE.rglob("*.py")
        if not _in_agent(path)
        and not _is_adapter(path)
        and not _is_layout(path)
        and not _is_storage_clients(path)
    )
    assert f"{PACKAGE}.analyst.render" in modules and f"{PACKAGE}.cli" in modules
    assert f"{PACKAGE}.analyst.providers.bedrock_config" in modules
    assert f"{PACKAGE}.ui" in modules and f"{PACKAGE}.ui.labels" in modules
    assert f"{PACKAGE}.storage.dynamodb" in modules and f"{PACKAGE}.storage.s3" in modules
    script = "\n".join(
        [
            "import importlib, sys",
            *(f"importlib.import_module({name!r})" for name in modules),
            f"optional = {sorted(AGENT_LIBRARIES | BEDROCK_LIBRARIES | UI_LIBRARIES | AWS_LIBRARIES)!r}",
            "print('\\n'.join(sorted(m for m in sys.modules if m.split('.')[0] in optional)))",
        ]
    )
    result = subprocess.run(
        [sys.executable, "-c", script], capture_output=True, text=True, check=False
    )
    assert result.returncode == 0, result.stderr
    assert result.stdout.strip() == ""


def _ingestion_modules() -> list[Path]:
    return sorted((SOURCE / INGESTION).rglob("*.py"))


def test_registration_imports_only_identity_and_source_declarations() -> None:
    allowed = INGESTION_DEPENDENCIES | {name.rpartition(".")[0] for name in INGESTION_DEPENDENCIES}
    found = sorted(
        f"{_module_name(path)} imports {imported}"
        for path in _ingestion_modules()
        for imported in _imports(_module_name(path), path)
        if not imported.startswith(f"{PACKAGE}.{INGESTION}") and imported not in allowed
    )
    assert not found, "\n".join(found)
    assert not [f"{path.name}: {n}" for path in _ingestion_modules() for n in _third_party(path)]


def test_registration_reaches_no_higher_layer_and_no_network_library() -> None:
    start = {_module_name(path) for path in _ingestion_modules()}
    reached = _reachable(start)
    higher = sorted(module for module in reached if module.split(".")[1] in HIGHER_LAYERS)
    assert not higher, "\n".join(_chain(reached, module) for module in higher)
    found = []
    for module in sorted(reached):
        path = _module_path(module)
        assert path is not None, module
        for node in ast.walk(ast.parse(path.read_text("utf-8"), filename=str(path))):
            if isinstance(node, ast.Import):
                names = [alias.name for alias in node.names]
            elif isinstance(node, ast.ImportFrom) and not node.level and node.module:
                names = [node.module]
            else:
                continue
            found += [f"{module}: {n}" for n in names if n.split(".")[0] in NETWORK_MODULES]
    assert not found, "\n".join(found)


def test_importing_registration_loads_no_socket() -> None:
    modules = [_module_name(path) for path in _ingestion_modules()]
    assert f"{PACKAGE}.{INGESTION}.memory" in modules
    script = "\n".join(
        [
            "import importlib, sys",
            *(f"importlib.import_module({name!r})" for name in modules),
            "print('\\n'.join(sorted(m for m in sys.modules if m in ('socket', 'ssl'))))",
        ]
    )
    result = subprocess.run(
        [sys.executable, "-c", script], capture_output=True, text=True, check=False
    )
    assert result.returncode == 0, result.stderr
    assert result.stdout.strip() == ""


def test_nothing_else_in_the_package_imports_registration() -> None:
    importers = sorted(
        f"{module} imports {imported}"
        for path in SOURCE.rglob("*.py")
        if (module := _module_name(path)).split(".")[1:2]
        not in ([INGESTION], [STORAGE], [ENTRYPOINTS], [PROCESSING])
        for imported in _imports(module, path)
        if imported.split(".")[1:2] == [INGESTION]
    )
    assert not importers, "\n".join(importers)


def _processing_modules() -> list[Path]:
    return sorted((SOURCE / PROCESSING).rglob("*.py"))


def test_processing_imports_only_registration_and_the_cur_delivery_parser() -> None:
    assert SOURCE / PROCESSING / "readiness.py" in _processing_modules()
    allowed = PROCESSING_DEPENDENCIES | {
        prefix
        for name in PROCESSING_DEPENDENCIES
        for prefix in (".".join(name.split(".")[:end]) for end in range(2, name.count(".") + 1))
    }
    found = sorted(
        f"{_module_name(path)} imports {imported}"
        for path in _processing_modules()
        for imported in _imports(_module_name(path), path)
        if imported.split(".")[1:2] not in ([PROCESSING], [INGESTION]) and imported not in allowed
    )
    assert not found, "\n".join(found)
    assert not [f"{path.name}: {n}" for path in _processing_modules() for n in _third_party(path)]


def test_processing_reaches_no_higher_layer_and_no_network_library() -> None:
    reached = _reachable({_module_name(path) for path in _processing_modules()})
    assert f"{PACKAGE}.normalization.parsers.cur_delivery" in reached
    higher = sorted(
        module
        for module in reached
        if module.split(".")[1] in (*HIGHER_LAYERS, STORAGE, ENTRYPOINTS)
    )
    assert not higher, "\n".join(_chain(reached, module) for module in higher)
    found = []
    for module in sorted(reached):
        path = _module_path(module)
        assert path is not None, module
        for node in ast.walk(ast.parse(path.read_text("utf-8"), filename=str(path))):
            if isinstance(node, ast.Import):
                names = [alias.name for alias in node.names]
            elif isinstance(node, ast.ImportFrom) and not node.level and node.module:
                names = [node.module]
            else:
                continue
            found += [
                f"{module}: {n}"
                for n in names
                if n.split(".")[0] in NETWORK_MODULES and n not in TEXT_ONLY_MODULES
            ]
    assert not found, "\n".join(found)


def test_importing_processing_loads_no_socket() -> None:
    modules = [_module_name(path) for path in _processing_modules()]
    script = "\n".join(
        [
            "import importlib, sys",
            *(f"importlib.import_module({name!r})" for name in modules),
            "print('\\n'.join(sorted(m for m in sys.modules if m in ('socket', 'ssl'))))",
        ]
    )
    result = subprocess.run(
        [sys.executable, "-c", script], capture_output=True, text=True, check=False
    )
    assert result.returncode == 0, result.stderr
    assert result.stdout.strip() == ""


def test_nothing_else_in_the_package_imports_processing() -> None:
    importers = sorted(
        f"{module} imports {imported}"
        for path in SOURCE.rglob("*.py")
        if (module := _module_name(path)).split(".")[1:2] != [PROCESSING]
        for imported in _imports(module, path)
        if imported.split(".")[1:2] == [PROCESSING]
    )
    assert not importers, "\n".join(importers)


def _storage_modules() -> list[Path]:
    return sorted((SOURCE / STORAGE).rglob("*.py"))


def test_the_adapters_import_only_registration_and_the_standard_library() -> None:
    found = sorted(
        f"{_module_name(path)} imports {imported}"
        for path in _storage_modules()
        for imported in _imports(_module_name(path), path)
        if imported.split(".")[1:2] not in ([STORAGE], [INGESTION])
    )
    assert not found, "\n".join(found)
    third_party = {
        path.name: set(_third_party(path)) for path in _storage_modules() if _third_party(path)
    }
    assert third_party == {"clients.py": set(AWS_LIBRARIES)}


def test_nothing_else_in_the_package_imports_the_adapters() -> None:
    importers = sorted(
        f"{module} imports {imported}"
        for path in SOURCE.rglob("*.py")
        if (module := _module_name(path)).split(".")[1:2] not in ([STORAGE], [ENTRYPOINTS])
        for imported in _imports(module, path)
        if imported.split(".")[1:2] == [STORAGE]
    )
    assert not importers, "\n".join(importers)


def test_only_the_client_module_of_the_adapters_imports_a_network_library() -> None:
    found = []
    for path in _storage_modules():
        for node in ast.walk(ast.parse(path.read_text("utf-8"), filename=str(path))):
            if isinstance(node, ast.Import):
                names = [alias.name for alias in node.names]
            elif isinstance(node, ast.ImportFrom) and not node.level and node.module:
                names = [node.module]
            else:
                continue
            allowed = AWS_LIBRARIES if _is_storage_clients(path) else frozenset()
            found += [
                f"{path.name}: {n}"
                for n in names
                if n.split(".")[0] in NETWORK_MODULES and n.split(".")[0] not in allowed
            ]
    assert not found, "\n".join(found)


def test_importing_the_adapters_but_the_clients_loads_no_socket_or_aws_library() -> None:
    modules = [_module_name(p) for p in _storage_modules() if not _is_storage_clients(p)]
    assert f"{PACKAGE}.{STORAGE}.dynamodb" in modules
    script = "\n".join(
        [
            "import importlib, sys",
            *(f"importlib.import_module({name!r})" for name in modules),
            "print('\\n'.join(sorted(m for m in sys.modules",
            "    if m in ('socket', 'ssl') or m.split('.')[0] in ('boto3', 'botocore'))))",
        ]
    )
    result = subprocess.run(
        [sys.executable, "-c", script], capture_output=True, text=True, check=False
    )
    assert result.returncode == 0, result.stderr
    assert result.stdout.strip() == ""


def _entrypoint_modules() -> list[Path]:
    return sorted((SOURCE / ENTRYPOINTS).rglob("*.py"))


def test_the_entry_points_import_only_registration_the_adapters_and_the_standard_library():
    names = {path.name for path in _entrypoint_modules()}
    assert {"register_raw_object.py", "operate_registration.py", "runtime.py"} <= names
    found = sorted(
        f"{_module_name(path)} imports {imported}"
        for path in _entrypoint_modules()
        for imported in _imports(_module_name(path), path)
        if imported.split(".")[1:2] not in ([ENTRYPOINTS], [INGESTION], [STORAGE])
    )
    assert not found, "\n".join(found)
    assert not [f"{path.name}: {n}" for path in _entrypoint_modules() for n in _third_party(path)]


def test_the_entry_points_import_the_sdk_clients_only_inside_a_function() -> None:
    clients = f"{PACKAGE}.{STORAGE}.clients"
    for path in _entrypoint_modules():
        tree = ast.parse(path.read_text("utf-8"))
        top = [
            node
            for node in tree.body
            if isinstance(node, ast.ImportFrom)
            and (
                node.module == clients
                or any(f"{node.module}.{a.name}" == clients for a in node.names)
            )
        ]
        assert not top, path.name


def test_nothing_in_the_package_imports_the_entry_points() -> None:
    importers = sorted(
        f"{module} imports {imported}"
        for path in SOURCE.rglob("*.py")
        if (module := _module_name(path)).split(".")[1:2] != [ENTRYPOINTS]
        for imported in _imports(module, path)
        if imported.split(".")[1:2] == [ENTRYPOINTS]
    )
    assert not importers, "\n".join(importers)
