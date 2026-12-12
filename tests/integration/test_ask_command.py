"""The ask command without a model: help, one tool's result, the data preview, and refusals.

Everything here runs in the base installation, with no optional package, and again with
the agent packages hidden when they are installed, so `--tool` and `--preview-data` are
shown to need none of them. A conversation without the agent packages exits with the
installation guidance, and a Bedrock model without the Bedrock packages with its own: both
send the user to a checkout of the same version, never to a package index, and are checked
from a directory outside the repository and from the checkout the tests run in, where every
file and extra the guidance names must exist. Every
command line that combines options wrongly, or configures Bedrock in a way the program
cannot vouch for, is refused before anything is read, and a provider this version does not
support is refused without contacting anything.
"""

import hashlib
import json
import re
import shutil
import sys
import tomllib
from importlib.metadata import version
from importlib.resources import as_file
from pathlib import Path

import pytest
from ask_support import AGENT_PACKAGES, BEDROCK_PACKAGES, Ask, write_script

from ai_cost_intelligence import cli
from ai_cost_intelligence.analyst.facts import to_model
from ai_cost_intelligence.analyst.limits import LIMITS
from ai_cost_intelligence.analyst.preview import reachable
from ai_cost_intelligence.analyst.source import open_published_run, open_scenario
from ai_cost_intelligence.analyst.tools import TOOLS, Analyst
from ai_cost_intelligence.application.inputs import demo_scenario_directory

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "analyst"))
from analyst_inputs import INJECTED_APPLICATION, INJECTED_DESCRIPTION, INJECTED_TAG, _inject

THREAD = "0123456789abcdef0123456789abcdef"
SONNET = "us.anthropic.claude-sonnet-4-6"
BASE = "anthropic.claude-sonnet-4-6"
PROFILE_ARN = "arn:aws:bedrock:us-east-1:123456789012:application-inference-profile/a1b2c3d4"
REPOSITORY = Path(__file__).resolve().parents[2]
_INSTALL = re.compile(
    r'^ +python -m pip install -c constraints/(\w+)\.txt "\.\[(\w+)\]"$', re.MULTILINE
)


def _bedrock(model: str, region: str = "us-east-1", *more: str) -> list[str]:
    return ["--input", "S", "--model", f"bedrock:{model}", "--region", region, *more]


@pytest.fixture(scope="module")
def sources(tmp_path_factory: pytest.TempPathFactory) -> dict[str, Path]:
    """The demo as a scenario directory, its published run, and an injected copy."""
    root = tmp_path_factory.mktemp("ask inputs")
    scenario = root / "demo scenario"
    with as_file(demo_scenario_directory()) as packaged:
        shutil.copytree(packaged, scenario)
    published = root / "demo published"
    assert cli.main(["run", "--input", str(scenario), "--output", str(published)]) == 0
    injected = root / "injected"
    shutil.copytree(scenario, injected)
    _inject(injected)
    return {"scenario": scenario, "published": published, "injected": injected}


@pytest.fixture
def ask(outside: Path, tmp_path: Path) -> Ask:
    return Ask(outside, tmp_path / "guard", tmp_path / "attempts.log")


def _guides_to_a_checkout(text: str, *extras: str) -> None:
    """The text sends the user to a checkout of this version, and to the checkout's own
    constraints file and extra, never to a package index; and in the checkout the tests run
    in, every file, extra and version it names is there."""
    installed = version(cli.DISTRIBUTION)
    prose = " ".join(text.split())  # Help text is wrapped; a message is not.
    assert f"{cli.DISTRIBUTION}[" not in text
    assert (
        "This program is not published on a package index, so install them from a checkout "
        f"of its source at the same version as this command ({installed}). In the "
        "checkout's top directory, run:"
    ) in prose
    assert _INSTALL.findall(text) == [(extra, extra) for extra in extras]
    project = tomllib.loads((REPOSITORY / "pyproject.toml").read_text("utf-8"))["project"]
    assert project["name"] == cli.DISTRIBUTION and project["version"] == installed
    for extra in extras:
        assert extra in project["optional-dependencies"]
        assert (REPOSITORY / "constraints" / f"{extra}.txt").is_file()


def _entries(directory: Path) -> list[str]:
    return sorted(entry.name for entry in directory.iterdir())


@pytest.fixture(params=["outside", "checkout"])
def anywhere(request, outside: Path, tmp_path: Path) -> Ask:
    """The command run from a directory outside the repository, or from the checkout."""
    where = outside if request.param == "outside" else REPOSITORY
    return Ask(where, tmp_path / "guard", tmp_path / "attempts.log")


def _tree(directory: Path) -> dict[str, str]:
    return {
        str(p.relative_to(directory)): hashlib.sha256(p.read_bytes()).hexdigest()
        for p in sorted(directory.rglob("*"))
        if p.is_file()
    }


# --- Help --------------------------------------------------------------------------------


def test_top_level_help_names_the_ask_command(ask: Ask) -> None:
    completed = ask("--help")
    assert completed.returncode == 0, completed.stderr
    assert "ask" in completed.stdout and "see ask --help" in completed.stdout


def test_ask_help_describes_its_modes_models_and_exit_statuses(ask: Ask) -> None:
    completed = ask("ask", "--help")
    assert completed.returncode == 0, completed.stderr
    text = completed.stdout
    for option in (
        "--input",
        "--published",
        "--model",
        "--question",
        "--session-db",
        "--resume",
        "--list-sessions",
        "--forget",
        "--tool",
        "--arg",
        "--preview-data",
        "--region",
        "--base-model",
        "--yes",
    ):
        assert option in text, option
    for status in ("0  answered", "5  the model", "6  --question", "7  --question", "8  the"):
        assert status in text, status
    assert "scripted:FILE" in text and "bedrock:PROFILE" in text
    assert "There is no default model or Region." in text
    _guides_to_a_checkout(text, "agent", "bedrock")
    for command in (":evidence E3", ":activity", ":sent", ":quit"):
        assert command in text


# --- One tool, and the preview -----------------------------------------------------------


def _analyst(path: Path, kind: str) -> Analyst:
    report = open_scenario(path) if kind == "scenario" else open_published_run(path)
    return Analyst(report, page_bytes=LIMITS.result_bytes)


@pytest.mark.parametrize("hidden", [(), AGENT_PACKAGES], ids=["installed", "agent-hidden"])
@pytest.mark.parametrize(
    ("tool", "arguments"),
    [
        ("overview", {}),
        ("financial_summary", {"after": "rows:1"}),
        ("request_detail", {"request": "R2"}),
        ("revision_difference", {"earlier": "V1", "later": "V2"}),
        ("request_detail", {"request": "R99"}),
        ("compare_facts", {"left": "F1", "right": "F2"}),
    ],
)
def test_a_tool_prints_its_model_facing_result_from_either_input(
    ask: Ask, sources, tool: str, arguments: dict[str, str], hidden
) -> None:
    given = [f"--arg={name}={value}" for name, value in arguments.items()]
    outputs = []
    for kind in ("scenario", "published"):
        option = "--input" if kind == "scenario" else "--published"
        completed = ask("ask", option, str(sources[kind]), "--tool", tool, *given, hide=hidden)
        assert completed.returncode == 0, completed.stderr
        assert completed.stderr == ""
        printed = json.loads(completed.stdout)
        expected = to_model(_analyst(sources[kind], kind).call(tool, arguments))
        assert printed == json.loads(json.dumps(expected))
        outputs.append(printed)
    if tool != "overview":  # The overview says which kind of input it read.
        assert outputs[0] == outputs[1]


@pytest.mark.parametrize("hidden", [(), AGENT_PACKAGES], ids=["installed", "agent-hidden"])
def test_the_preview_lists_every_reachable_fact_and_row_from_either_input(
    ask: Ask, sources, hidden
) -> None:
    for kind in ("scenario", "published"):
        option = "--input" if kind == "scenario" else "--published"
        completed = ask("ask", option, str(sources[kind]), "--preview-data", hide=hidden)
        assert completed.returncode == 0, completed.stderr
        assert completed.stderr == ""
        text = completed.stdout
        assert text.startswith("Report-derived data a hosted model could be given")
        assert "This is an upper bound, not a request." in text
        assert "(declared synthetic)" in text
        report = open_scenario(sources[kind]) if kind == "scenario" else None
        found = reachable(report or open_published_run(sources[kind]))
        lines = text.splitlines()
        facts_at = lines.index(f"Facts ({len(found.facts)} distinct):")
        rows_at = lines.index(f"Rows ({len(found.rows)} distinct):")
        assert [json.loads(line) for line in lines[facts_at + 1 : rows_at - 1]] == found.facts
        assert [json.loads(line) for line in lines[rows_at + 1 :]] == found.rows


def test_the_preview_and_tools_hold_no_report_text(ask: Ask, sources) -> None:
    injected = str(sources["injected"])
    preview = ask("ask", "--input", injected, "--preview-data")
    assert preview.returncode == 0, preview.stderr
    outputs = [preview.stdout]
    for tool in TOOLS:
        arguments = ["--arg", "text=contract"] if tool == "find" else []
        if tool in ("request_detail", "allocation_line", "compare_facts"):
            continue
        completed = ask("ask", "--input", injected, "--tool", tool, *arguments)
        assert completed.returncode == 0, completed.stderr
        outputs.append(completed.stdout)
    for text in (INJECTED_DESCRIPTION, INJECTED_APPLICATION, INJECTED_TAG, "contract-analyzer"):
        for output in outputs:
            assert text not in output


def test_tools_and_the_preview_leave_the_input_untouched_and_write_nothing(
    ask: Ask, sources
) -> None:
    before = {kind: _tree(path) for kind, path in sources.items()}
    for kind, option in (("scenario", "--input"), ("published", "--published")):
        assert ask("ask", option, str(sources[kind]), "--preview-data").returncode == 0
        assert ask("ask", option, str(sources[kind]), "--tool", "allocation").returncode == 0
    assert {kind: _tree(path) for kind, path in sources.items()} == before
    assert list(ask.cwd.iterdir()) == []


def test_a_preview_counts_every_fact_any_single_call_returns(sources) -> None:
    """The preview is an upper bound: an independent sweep of calls finds nothing more."""
    from analyst_inputs import every_result

    report = open_scenario(sources["injected"])
    found = reachable(report)

    def same(value: object) -> object:
        # Fact and evidence ids follow reading order, so they are left out of the match.
        if isinstance(value, dict):
            return {k: same(v) for k, v in value.items() if k not in ("id", "evidence", "operands")}
        if isinstance(value, list):
            return [same(v) for v in value]
        if isinstance(value, str) and value[:1] in "FE" and value[1:].isdigit():
            return value[0]
        return value

    previewed = {json.dumps(same(f), sort_keys=True) for f in found.facts}
    rows = {json.dumps(same(r), sort_keys=True) for r in found.rows}
    analyst = Analyst(report, page_bytes=LIMITS.result_bytes)
    for result in every_result(analyst):
        payload = to_model(result)
        for fact in payload["facts"]:
            assert json.dumps(same(fact), sort_keys=True) in previewed
        if result.tool != "find":
            for row in payload["rows"]:
                assert json.dumps(same(row), sort_keys=True) in rows


# --- Without the agent packages ----------------------------------------------------------


@pytest.mark.parametrize(
    "args",
    [
        ["--input", "{scenario}", "--model", "scripted:{script}"],
        ["--published", "{published}", "--model", "scripted:{script}", "--question", "Why?"],
        ["--session-db", "{db}", "--resume", THREAD, "--model", "scripted:{script}"],
        ["--session-db", "{db}", "--list-sessions"],
        ["--session-db", "{db}", "--forget", THREAD],
    ],
    ids=["conversation", "one-shot", "resume", "list", "forget"],
)
def test_without_the_agent_packages_the_command_says_what_to_install(
    anywhere: Ask, sources, tmp_path: Path, args: list[str]
) -> None:
    script = write_script(tmp_path / "script.json", [{"text": "unused"}])
    values = {**{k: str(v) for k, v in sources.items()}, "script": script, "db": "s.db"}
    before = _entries(anywhere.cwd)
    completed = anywhere("ask", *[a.format(**values) for a in args], hide=AGENT_PACKAGES)
    assert completed.returncode == cli.EXIT_MODEL_ERROR
    assert completed.stdout == ""
    assert "optional agent dependencies, which are not installed" in completed.stderr
    assert "Nothing was read or sent." in completed.stderr
    _guides_to_a_checkout(completed.stderr, "agent")
    assert _entries(anywhere.cwd) == before


@pytest.mark.parametrize("hidden", [(), AGENT_PACKAGES], ids=["installed", "agent-hidden"])
def test_a_provider_this_version_lacks_is_refused_without_contacting_anything(
    ask: Ask, sources, hidden
) -> None:
    completed = ask(
        "ask",
        "--published",
        str(sources["published"]),
        "--model",
        "openrouter:anthropic/claude-model",
        "--question",
        "What is the variance?",
        hide=hidden,
    )
    assert completed.returncode == cli.EXIT_MODEL_ERROR
    assert "the openrouter provider is not available in this version" in completed.stderr
    assert "no service was contacted" in completed.stderr
    assert completed.stdout == ""


@pytest.mark.parametrize(
    "hidden",
    [AGENT_PACKAGES, BEDROCK_PACKAGES, ("langchain_aws",), ("boto3", "botocore")],
    ids=["agent-hidden", "bedrock-hidden", "adapter-hidden", "sdk-hidden"],
)
@pytest.mark.parametrize("one_shot", [False, True], ids=["conversation", "one-shot"])
def test_without_the_bedrock_packages_the_command_says_what_to_install(
    anywhere: Ask, sources, hidden, one_shot: bool
) -> None:
    question = ["--question", "What is the variance?", "--yes"] if one_shot else []
    before = _entries(anywhere.cwd)
    completed = anywhere(
        "ask", "--published", str(sources["published"]), "--session-db", "s.db",
        "--model", "bedrock:us.anthropic.claude-sonnet-4-6", "--region", "us-east-1", *question,
        stdin="yes\nWhat is the variance?\n", hide=hidden,
    )  # fmt: skip
    assert completed.returncode == cli.EXIT_MODEL_ERROR, completed.stderr
    assert completed.stdout == ""
    assert "Bedrock models need the optional bedrock dependencies" in completed.stderr
    assert "Nothing was read or sent." in completed.stderr
    _guides_to_a_checkout(completed.stderr, "bedrock")
    assert _entries(anywhere.cwd) == before


# --- Refusals before anything is read ----------------------------------------------------


@pytest.mark.parametrize(
    ("args", "message"),
    [
        ([], "ask needs --input DIR or --published DIR"),
        (["--input", "S"], "a conversation needs --model MODEL"),
        (["--input", "S", "--question", "Why?"], "a conversation needs --model MODEL"),
        (["--input", "S", "--published", "P", "--model", "scripted:x"], "not allowed with"),
        (["--input", "S", "--model", "gpt-5"], "--model must be scripted:FILE or bedrock:"),
        (["--input", "S", "--model", "scripted:"], "--model must be scripted:FILE or bedrock:"),
        (["--input", "S", "--model", f"bedrock:{SONNET}"], "needs --region REGION"),
        (_bedrock(SONNET, "us_east_1"), "'us_east_1' is not an AWS Region name"),
        (_bedrock(SONNET, "eu-west-1"), "is documented for requests from us-east-1, us-east-2"),
        (_bedrock("anthropic.claude-sonnet-4-6"), "is called through an inference profile"),
        (_bedrock("global.anthropic.claude-sonnet-4-6"), "global inference profiles are not"),
        (_bedrock("us.anthropic.claude-opus-5-5"), "is not on the allowlist"),
        (_bedrock("gpt-5"), "is not a Bedrock model or profile id"),
        (_bedrock("arn:aws:bedrock:us-east-1:123456789012:foundation-model/x"), "only ARNs"),
        (_bedrock(PROFILE_ARN), "needs --base-model MODEL-ID"),
        (_bedrock(PROFILE_ARN, "us-west-2", "--base-model", BASE), "names the Region us-east-1"),
        (_bedrock(PROFILE_ARN, "us-east-1", "--base-model", "amazon.nova"), "must be an allow"),
        (_bedrock(SONNET, "us-east-1", "--base-model", BASE), "--base-model is given only with"),
        (_bedrock(SONNET, "us-east-1", "--question", "Why?"), "needs --yes, which agrees"),
        (
            ["--session-db", "d", "--resume", THREAD, *_bedrock(SONNET)[2:], "--question", "W?"],
            "needs --yes, which agrees",
        ),
        (["--input", "S", "--model", "scripted:x", "--yes"], "--yes is used only with a bedrock"),
        (["--input", "S", "--model", "scripted:x", "--region", "us-east-1"], "--region is used"),
        (["--input", "S", "--tool", "overview", "--region", "us-east-1"], "drop --region"),
        (["--input", "S", "--preview-data", "--yes"], "drop --yes"),
        (["--session-db", "d", "--list-sessions", "--base-model", BASE], "drop --base-model"),
        (["--input", "S", "--model", "scripted:x", "--question", "  "], "--question needs text"),
        (["--tool", "overview"], "--tool needs --input DIR or --published DIR"),
        (["--input", "S", "--tool", "overview", "--model", "scripted:x"], "drop --model"),
        (["--input", "S", "--preview-data", "--session-db", "d"], "drop --session-db"),
        (["--input", "S", "--preview-data", "--question", "Why?"], "drop --question"),
        (["--input", "S", "--preview-data", "--tool", "overview"], "not allowed with"),
        (["--input", "S", "--tool", "nope"], "unknown tool 'nope'"),
        (["--input", "S", "--tool", "overview", "--arg", "request=R1"], "overview takes"),
        (["--input", "S", "--tool", "request_detail", "--arg", "R1"], "--arg takes NAME=VALUE"),
        (
            [
                "--input",
                "S",
                "--tool",
                "request_detail",
                "--arg",
                "request=R1",
                "--arg",
                "request=R2",
            ],
            "--arg request is given twice",
        ),
        (["--input", "S", "--preview-data", "--arg", "a=b"], "--arg is used only with --tool"),
        (["--list-sessions"], "--list-sessions needs --session-db PATH"),
        (["--session-db", "d", "--list-sessions", "--input", "S"], "drop --input"),
        (["--session-db", "d", "--forget", THREAD, "--model", "scripted:x"], "drop --model"),
        (["--session-db", "d", "--forget", "abc"], "32 lowercase hexadecimal digits"),
        (["--resume", THREAD, "--model", "scripted:x"], "--resume needs --session-db PATH"),
        (["--session-db", "d", "--resume", THREAD], "--resume needs --model MODEL"),
        (
            ["--session-db", "d", "--resume", THREAD, "--model", "scripted:x", "--input", "S"],
            "stays bound to the input it began with",
        ),
        (["--session-db", "d", "--resume", THREAD, "--list-sessions"], "not allowed with"),
    ],
)
def test_a_wrong_combination_is_refused_before_anything_is_read(
    ask: Ask, args: list[str], message: str
) -> None:
    completed = ask("ask", *args)
    assert completed.returncode == cli.EXIT_USAGE_ERROR
    assert completed.stdout == ""
    assert completed.stderr.startswith("usage: ai-cost-intelligence ask")
    assert message in completed.stderr
    assert list(ask.cwd.iterdir()) == []


@pytest.mark.parametrize("option", ["--input", "--published"])
def test_a_missing_input_is_an_input_error(ask: Ask, option: str) -> None:
    completed = ask("ask", option, "nowhere", "--preview-data")
    assert completed.returncode == cli.EXIT_INPUT_ERROR
    assert completed.stderr.startswith("ai-cost-intelligence: error: invalid input:")
    assert completed.stdout == ""


def test_the_existing_commands_keep_their_output_and_statuses(ask: Ask, sources) -> None:
    """ask adds a command; demo and run publish what they did, with the statuses they had."""
    completed = ask("run", "--input", str(sources["scenario"]), "--output", "out")
    assert completed.returncode == cli.EXIT_OK, completed.stderr
    for name in cli.OUTPUT_FILES:
        assert (ask.cwd / "out" / name).read_bytes() == (sources["published"] / name).read_bytes()
    assert ask("run", "--input", "nowhere", "--output", "x").returncode == cli.EXIT_INPUT_ERROR
    assert ask("run", "--input", str(sources["scenario"])).returncode == cli.EXIT_USAGE_ERROR
    refused = ask("demo", "--output", "out")
    assert refused.returncode == cli.EXIT_OUTPUT_ERROR
