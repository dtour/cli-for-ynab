import json
import subprocess
import sys

import pytest
from conftest import BUDGET, DINING, GROCERIES, OTHER_BUDGET
from typer.testing import CliRunner

from ynab_cli import cli
from ynab_cli.config import write_config

runner = CliRunner()


@pytest.fixture
def wired(fake, monkeypatch):
    monkeypatch.setattr(cli, "Client", lambda *args: fake)
    write_config({"aliases": {"main": BUDGET, "other": OTHER_BUDGET}})
    return fake


def test_help_needs_no_credentials():
    result = runner.invoke(cli.app, ["--help"])
    assert result.exit_code == 0
    assert "transactions" in result.stdout


def test_agent_guide_needs_no_credentials():
    result = runner.invoke(cli.app, ["guide"])
    assert result.exit_code == 0, result.exception
    assert "categorization automatically" in result.stdout
    assert "Only after approval" in result.stdout


def test_alias_selects_other_budget(wired):
    result = runner.invoke(cli.app, ["--budget", "other", "transactions", "list"])
    assert result.exit_code == 0, result.exception
    assert json.loads(result.stdout)["meta"]["budget_id"] == OTHER_BUDGET
    assert wired.reads[0][0] == OTHER_BUDGET


def test_missing_budget_is_json_error(wired):
    result = runner.invoke(cli.app, ["accounts", "list"])
    assert result.exit_code == 2
    assert result.stdout == ""
    assert json.loads(result.stderr)["error"]["code"] == "budget_required"


def test_list_discloses_truncation(wired):
    wired.rows *= 3
    result = runner.invoke(cli.app, ["--budget", "main", "transactions", "list", "--limit", "1"])
    meta = json.loads(result.stdout)["meta"]
    assert meta["truncated"] is True
    assert meta["total_count"] == 3


def test_target_command_produces_preview_only(wired):
    result = runner.invoke(
        cli.app,
        [
            "--budget",
            "main",
            "categories",
            "target",
            GROCERIES,
            "--amount",
            "300.50",
            "--frequency",
            "monthly",
        ],
    )
    assert result.exit_code == 0, result.exception
    data = json.loads(result.stdout)
    assert data["data"]["proposal"]["operations"][0]["after"]["goal_target"] == 300500
    assert data["meta"]["status"] == "requires_approval"
    assert not wired.writes


def test_categorize_batch_accepts_stdin(wired):
    result = runner.invoke(
        cli.app,
        ["--budget", "main", "transactions", "categorize-batch", "--file", "-"],
        input=json.dumps([{"id": "tx-1", "category_id": GROCERIES}]),
    )
    assert result.exit_code == 0, result.exception
    assert len(wired.writes) == 1


def test_invalid_dates_fail_before_api(wired):
    result = runner.invoke(
        cli.app, ["--budget", "main", "reports", "spending", "--month", "2026-13"]
    )
    assert result.exit_code == 2
    assert not wired.reads


def test_delta_queries_require_complete_results(wired):
    result = runner.invoke(
        cli.app, ["--budget", "main", "transactions", "list", "--knowledge", "17"]
    )
    assert result.exit_code == 2
    assert json.loads(result.stderr)["error"]["code"] == "invalid_delta_query"
    assert not wired.reads


def test_delta_queries_cannot_be_narrowed_to_rows_needing_a_category(wired):
    options = ["--knowledge", "17", "--since", "2026-01-01", "--limit", "0"]
    result = runner.invoke(
        cli.app,
        ["--budget", "main", "transactions", "list", *options, "--type", "uncategorized"],
    )
    assert result.exit_code == 2
    assert json.loads(result.stderr)["error"]["code"] == "invalid_delta_query"
    assert not wired.reads


def test_uncategorized_lists_only_rows_that_need_a_category(wired, monkeypatch):
    accounts = [
        {"id": "account-1", "name": "Current", "on_budget": True},
        {"id": "savings", "name": "Savings", "on_budget": True},
        {"id": "pension", "name": "Pension", "on_budget": False},
    ]
    monkeypatch.setattr(wired, "accounts", lambda budget: accounts)
    row = wired.rows[0]
    wired.rows += [
        {**row, "id": "between-accounts", "transfer_account_id": "savings"},
        {**row, "id": "in-tracking-account", "account_id": "pension"},
        {**row, "id": "to-tracking-account", "transfer_account_id": "pension"},
    ]
    command = ["--budget", "main", "transactions", "list", "--limit", "0"]
    result = runner.invoke(cli.app, [*command, "--type", "uncategorized"])
    assert result.exit_code == 0, result.exception
    output = json.loads(result.stdout)
    ids = [item["id"] for item in output["data"]["transactions"]]
    assert ids == ["tx-1", "to-tracking-account"]
    assert output["meta"]["total_count"] == 2
    assert output["meta"]["excluded"] == {"transfers": 1, "tracking_accounts": 1}
    assert output["data"]["server_knowledge"] is None

    filtered = runner.invoke(cli.app, [*command, "--type", "uncategorized", "--account", "pension"])
    meta = json.loads(filtered.stdout)["meta"]
    assert meta["excluded"] == {"transfers": 0, "tracking_accounts": 1}

    everything = json.loads(runner.invoke(cli.app, command).stdout)
    assert everything["meta"]["total_count"] == 4
    assert "excluded" not in everything["meta"]


def test_delta_query_forwards_cursor_and_retains_tombstones(wired):
    wired.rows = [{"id": "deleted-id", "deleted": True}]
    result = runner.invoke(
        cli.app,
        [
            "--budget",
            "main",
            "transactions",
            "list",
            "--knowledge",
            "17",
            "--since",
            "2026-01-01",
            "--until",
            "2026-10-01",
            "--limit",
            "0",
        ],
    )
    assert result.exit_code == 0, result.exception
    assert wired.reads[0][1]["knowledge"] == 17
    assert json.loads(result.stdout)["data"]["transactions"] == wired.rows


def test_saved_proposals_are_private_and_never_overwritten(wired, tmp_path):
    path = tmp_path / "proposal.json"
    args = [
        "--budget",
        "main",
        "categories",
        "allocate",
        GROCERIES,
        "--month",
        "2026-10",
        "--amount",
        "300",
        "--save",
        str(path),
    ]
    result = runner.invoke(cli.app, args)
    assert result.exit_code == 0, result.exception
    contents = path.read_bytes()
    assert path.stat().st_mode & 0o777 == 0o600
    assert json.loads(contents)["budget_id"] == BUDGET
    repeated = runner.invoke(cli.app, args)
    assert repeated.exit_code == 2
    assert path.read_bytes() == contents
    assert not wired.writes


def test_apply_rejects_conflicting_explicit_budget(wired, tmp_path):
    path = tmp_path / "proposal.json"
    result = runner.invoke(
        cli.app,
        [
            "--budget",
            "main",
            "categories",
            "allocate",
            GROCERIES,
            "--month",
            "2026-10",
            "--amount",
            "300",
            "--save",
            str(path),
        ],
    )
    assert result.exit_code == 0
    identifier = json.loads(path.read_text())["id"]
    result = runner.invoke(
        cli.app,
        ["--budget", "other", "changes", "apply", str(path), "--approve", identifier],
    )
    assert result.exit_code == 2
    assert json.loads(result.stderr)["error"]["code"] == "budget_mismatch"
    assert not wired.writes


@pytest.mark.parametrize(
    "args,code", [(["--help"], 0), (["--version"], 0), (["--nonsense"], 2), (["auth", "login"], 2)]
)
def test_process_exit_codes_and_no_tracebacks(args, code):
    result = subprocess.run(
        [sys.executable, "-m", "ynab_cli", *args],
        stdin=subprocess.DEVNULL,
        capture_output=True,
        text=True,
    )
    assert result.returncode == code, result.stderr
    assert "Traceback" not in result.stderr
    if code:
        assert json.loads(result.stderr)["error"]


def run_target(*options):
    return runner.invoke(cli.app, ["--budget", "main", "categories", "target", GROCERIES, *options])


@pytest.mark.parametrize("frequency", ["yearly", "monthly"])
def test_recurring_target_accepts_its_next_due_date(wired, frequency):
    result = run_target("--amount", "1200", "--frequency", frequency, "--due", "2027-06-01")
    assert result.exit_code == 0, result.exception
    assert json.loads(result.stdout)["data"]["proposal"]["operations"][0]["after"] == {
        "goal_target": 1200000,
        "goal_frequency": frequency,
        "goal_target_date": "2027-06-01",
    }


@pytest.mark.parametrize(
    "options",
    [
        ["--amount", "1200", "--frequency", "yearly"],
        ["--amount", "50", "--frequency", "weekly", "--due", "2027-06-01"],
        ["--amount", "0", "--frequency", "monthly"],
        ["--amount", "0", "--due", "2027-06-01"],
    ],
)
def test_targets_ynab_would_reject_or_misread_are_refused(wired, options):
    result = run_target(*options)
    assert result.exit_code == 2
    assert json.loads(result.stderr)["error"]["code"] == "invalid_target"
    assert not wired.writes


def test_zero_target_is_shown_as_a_removal(wired, tmp_path):
    path = tmp_path / "removal.json"
    result = run_target("--amount", "0", "--save", str(path))
    assert result.exit_code == 0, result.exception
    output = json.loads(result.stdout)
    assert output["data"]["proposal"]["operations"][0]["after"] == {"goal_target": None}
    assert "removes" in output["meta"]["warning"]
    identifier = json.loads(path.read_text())["id"]
    applied = runner.invoke(cli.app, ["changes", "apply", str(path), "--approve", identifier])
    assert applied.exit_code == 0, applied.exception
    assert wired.writes == [("target", BUDGET, GROCERIES, {"goal_target": None})]


@pytest.mark.parametrize(
    ("option", "ids"),
    [
        (["--category", GROCERIES], ["split"]),
        (["--category", DINING], []),
        (["--payee", "butcher"], ["split"]),
        (["--payee", "shop"], ["tx-1", "split"]),
        (["--payee", "gone"], []),
    ],
)
def test_filters_match_the_live_parts_of_a_split(wired, option, ids):
    wired.rows.append(
        {
            **wired.rows[0],
            "id": "split",
            "subtransactions": [
                {"category_id": GROCERIES, "payee_name": "Butcher"},
                {"category_id": DINING, "payee_name": "Gone", "deleted": True},
                {"category_id": None, "payee_name": None},
            ],
        }
    )
    result = runner.invoke(cli.app, ["--budget", "main", "transactions", "list", *option])
    assert result.exit_code == 0, result.exception
    rows = json.loads(result.stdout)["data"]["transactions"]
    assert [row["id"] for row in rows] == ids


def test_new_one_off_target_is_refused_because_ynab_would_repeat_it(wired):
    result = run_target("--amount", "12000", "--due", "2027-06-01")
    assert result.exit_code == 2
    error = json.loads(result.stderr)["error"]
    assert error["code"] == "unsupported_target"
    assert "every month" in error["message"]


@pytest.mark.parametrize(
    "category", [{"goal_type": "TBD"}, {"category_group_name": "Credit Card Payments"}]
)
def test_due_date_is_accepted_where_ynab_does_not_repeat_it(wired, category):
    wired.cats[GROCERIES].update(category)
    result = run_target("--amount", "12000", "--due", "2027-06-01")
    assert result.exit_code == 0, result.exception
    assert "warning" not in json.loads(result.stdout)["meta"]


@pytest.mark.parametrize(
    ("goal_type", "options", "warned"),
    [
        (None, [], True),
        (None, ["--rollover", "add"], True),
        (None, ["--frequency", "weekly"], False),
        ("TBD", [], False),
    ],
)
def test_amount_alone_warns_when_ynab_would_create_a_monthly_target(
    wired, goal_type, options, warned
):
    wired.cats[GROCERIES]["goal_type"] = goal_type
    result = run_target("--amount", "300", *options)
    assert result.exit_code == 0, result.exception
    assert ("monthly" in json.loads(result.stdout)["meta"].get("warning", "")) is warned
