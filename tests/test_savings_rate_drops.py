from __future__ import annotations

import json
from pathlib import Path

import yaml
from typer.testing import CliRunner

from mx_bank_monitor import cli
from mx_bank_monitor.domain.savings_rate_drops import (
    DROP_ISSUE_LABEL,
    DROP_ISSUE_MARKER,
    DroppedProduct,
    ProductReading,
    compare_savings_rate_drops,
    decide_drop_issue_action,
    public_detail,
    render_drop_report_markdown,
)
from mx_bank_monitor.domain.savings_rates import (
    ProductEvaluation,
    SavingsRateStatus,
    parse_previous_state,
)

runner = CliRunner()
REPO_ROOT = Path(__file__).resolve().parents[1]


def _reading(
    product_id: str,
    *,
    published: bool,
    reason_codes: tuple[str, ...] = (),
    detail: str | None = None,
    institution: str = "Banco Uno",
    product: str = "Cuenta Digital a la vista",
    url: str = "https://bank.test/page",
) -> ProductReading:
    return ProductReading(
        product_id=product_id,
        institution=institution,
        product=product,
        url=url,
        published=published,
        reason_codes=reason_codes,
        detail=detail,
    )


def test_simulated_drop_reports_one_product_with_cause() -> None:
    previous = {
        "cuenta_digital": _reading("cuenta_digital", published=True),
        "siempre_enlace": _reading(
            "siempre_enlace",
            published=False,
            reason_codes=("link_only",),
            product="Solo enlace",
        ),
    }
    current = {
        "cuenta_digital": _reading(
            "cuenta_digital",
            published=False,
            reason_codes=("robots_disallowed",),
            detail="robots.txt returned HTTP 403",
        ),
        "siempre_enlace": _reading(
            "siempre_enlace",
            published=False,
            reason_codes=("link_only",),
            product="Solo enlace",
        ),
    }

    drops = compare_savings_rate_drops(
        previous_readings=previous,
        previous_drops=(),
        current_readings=current,
        first_run=False,
    )

    assert len(drops) == 1
    drop = drops[0]
    assert drop.product_id == "cuenta_digital"
    assert drop.cause_code == "robots_disallowed"
    assert drop.detail == "robots.txt returned HTTP 403"
    markdown = render_drop_report_markdown(drops)
    assert DROP_ISSUE_MARKER in markdown
    assert "Banco Uno" in markdown
    assert "Cuenta Digital a la vista" in markdown
    assert "robots_disallowed" in markdown
    assert "robots.txt returned HTTP 403" in markdown
    assert "https://bank.test/page" in markdown
    assert "Solo enlace" not in markdown


def test_unchanged_drop_stays_listed() -> None:
    previous_drop = DroppedProduct(
        product_id="cuenta_digital",
        institution="Banco Uno",
        product="Cuenta Digital a la vista",
        url="https://bank.test/page",
        cause_code="context_changed",
        explanation="El texto cercano a la tasa cambió.",
        detail=None,
    )
    current = {
        "cuenta_digital": _reading(
            "cuenta_digital",
            published=False,
            reason_codes=("context_changed",),
        )
    }

    drops = compare_savings_rate_drops(
        previous_readings={
            "cuenta_digital": _reading(
                "cuenta_digital",
                published=False,
                reason_codes=("context_changed",),
            )
        },
        previous_drops=(previous_drop,),
        current_readings=current,
        first_run=False,
    )

    assert [item.product_id for item in drops] == ["cuenta_digital"]
    assert drops[0].cause_code == "context_changed"


def test_recovery_clears_the_drop() -> None:
    previous_drop = DroppedProduct(
        product_id="cuenta_digital",
        institution="Banco Uno",
        product="Cuenta Digital a la vista",
        url="https://bank.test/page",
        cause_code="unreachable",
        explanation="No se pudo leer la página oficial.",
        detail=None,
    )
    drops = compare_savings_rate_drops(
        previous_readings={"cuenta_digital": _reading("cuenta_digital", published=False)},
        previous_drops=(previous_drop,),
        current_readings={"cuenta_digital": _reading("cuenta_digital", published=True)},
        first_run=False,
    )
    assert drops == ()
    assert "no hay productos caídos" in render_drop_report_markdown(drops).casefold()


def test_never_published_product_is_not_a_drop() -> None:
    drops = compare_savings_rate_drops(
        previous_readings={
            "nuevo": _reading("nuevo", published=False, reason_codes=("link_only",))
        },
        previous_drops=(),
        current_readings={
            "nuevo": _reading("nuevo", published=False, reason_codes=("quote_found",))
        },
        first_run=False,
    )
    assert drops == ()


def test_first_run_has_no_drops() -> None:
    drops = compare_savings_rate_drops(
        previous_readings={},
        previous_drops=(),
        current_readings={
            "cuenta_digital": _reading(
                "cuenta_digital",
                published=False,
                reason_codes=("robots_disallowed",),
            )
        },
        first_run=True,
    )
    assert drops == ()


def test_older_state_without_drop_fields_still_parses() -> None:
    parsed = parse_previous_state({"schema_version": 3, "products": {}})
    assert parsed.products == {}
    parsed_v1 = parse_previous_state({"schema_version": 1, "products": {}})
    assert parsed_v1.products == {}


def test_issue_action_keeps_exactly_one_open_issue() -> None:
    assert decide_drop_issue_action(open_issue_numbers=(), drop_count=1) == "create"
    assert decide_drop_issue_action(open_issue_numbers=(12,), drop_count=2) == "edit"
    assert decide_drop_issue_action(open_issue_numbers=(12,), drop_count=0) == "close"
    assert decide_drop_issue_action(open_issue_numbers=(), drop_count=0) == "none"
    try:
        decide_drop_issue_action(open_issue_numbers=(1, 2), drop_count=1)
    except ValueError as error:
        assert "one open" in str(error)
    else:
        raise AssertionError("multiple open issues must fail closed")


def test_cli_drop_report_writes_markdown_and_persists_drops(tmp_path: Path) -> None:
    previous_reading = {
        "schema_version": 1,
        "generado": "2026-12-28",
        "products": {
            "cuenta_digital": {
                "institucion": "Banco Uno",
                "producto": "Cuenta Digital a la vista",
                "url": "https://bank.test/page",
                "published": True,
                "reason_codes": [],
                "detail": None,
            }
        },
    }
    current_reading = {
        "schema_version": 1,
        "generado": "2026-12-29",
        "products": {
            "cuenta_digital": {
                "institucion": "Banco Uno",
                "producto": "Cuenta Digital a la vista",
                "url": "https://bank.test/page",
                "published": False,
                "reason_codes": ["robots_disallowed"],
                "detail": "robots.txt unavailable: transport: ConnectError",
            }
        },
    }
    previous_path = tmp_path / "previous-reading.json"
    current_path = tmp_path / "reading.json"
    report_path = tmp_path / "drops.md"
    drops_path = tmp_path / "drops.json"
    previous_path.write_text(json.dumps(previous_reading), encoding="utf-8")
    current_path.write_text(json.dumps(current_reading), encoding="utf-8")

    first = runner.invoke(
        cli.app,
        [
            "report-savings-rate-drops",
            "--current-reading",
            str(current_path),
            "--previous-reading",
            str(previous_path),
            "--output",
            str(report_path),
            "--drops",
            str(drops_path),
        ],
    )
    assert first.exit_code == 0, first.output
    markdown = report_path.read_text(encoding="utf-8")
    assert "robots_disallowed" in markdown
    assert "ConnectError" in markdown
    persisted = json.loads(drops_path.read_text(encoding="utf-8"))
    assert len(persisted["drops"]) == 1

    unchanged = runner.invoke(
        cli.app,
        [
            "report-savings-rate-drops",
            "--current-reading",
            str(current_path),
            "--previous-reading",
            str(current_path),
            "--previous-drops",
            str(drops_path),
            "--output",
            str(report_path),
            "--drops",
            str(drops_path),
        ],
    )
    assert unchanged.exit_code == 0, unchanged.output
    assert len(json.loads(drops_path.read_text(encoding="utf-8"))["drops"]) == 1

    recovered_reading = {
        "schema_version": 1,
        "generado": "2026-12-30",
        "products": {
            "cuenta_digital": {
                "institucion": "Banco Uno",
                "producto": "Cuenta Digital a la vista",
                "url": "https://bank.test/page",
                "published": True,
                "reason_codes": [],
                "detail": None,
            }
        },
    }
    recovered_path = tmp_path / "recovered.json"
    recovered_path.write_text(json.dumps(recovered_reading), encoding="utf-8")
    recovered = runner.invoke(
        cli.app,
        [
            "report-savings-rate-drops",
            "--current-reading",
            str(recovered_path),
            "--previous-reading",
            str(current_path),
            "--previous-drops",
            str(drops_path),
            "--output",
            str(report_path),
            "--drops",
            str(drops_path),
        ],
    )
    assert recovered.exit_code == 0, recovered.output
    assert json.loads(drops_path.read_text(encoding="utf-8"))["drops"] == []


def test_cli_previous_rates_from_older_artifact_detects_drop(tmp_path: Path) -> None:
    previous_rates = tmp_path / "rates.json"
    previous_rates.write_text(
        json.dumps(
            {
                "generado": "2026-12-28",
                "tasas": [
                    {
                        "id": "cuenta_digital",
                        "institucion": "Banco Uno",
                        "producto": "Cuenta Digital a la vista",
                        "url": "https://bank.test/page",
                    }
                ],
                "solo_enlace": [],
            }
        ),
        encoding="utf-8",
    )
    current_path = tmp_path / "reading.json"
    current_path.write_text(
        json.dumps(
            {
                "schema_version": 1,
                "generado": "2026-12-29",
                "products": {
                    "cuenta_digital": {
                        "institucion": "Banco Uno",
                        "producto": "Cuenta Digital a la vista",
                        "url": "https://bank.test/page",
                        "published": False,
                        "reason_codes": ["http_error"],
                        "detail": "HTTP 503",
                    }
                },
            }
        ),
        encoding="utf-8",
    )
    report_path = tmp_path / "drops.md"
    drops_path = tmp_path / "drops.json"
    result = runner.invoke(
        cli.app,
        [
            "report-savings-rate-drops",
            "--current-reading",
            str(current_path),
            "--previous-rates",
            str(previous_rates),
            "--output",
            str(report_path),
            "--drops",
            str(drops_path),
        ],
    )
    assert result.exit_code == 0, result.output
    persisted = json.loads(drops_path.read_text(encoding="utf-8"))
    assert persisted["drops"][0]["causa"] == "http_error"
    assert "HTTP 503" in report_path.read_text(encoding="utf-8")


def test_cli_first_run_without_previous_reading_has_no_drops(tmp_path: Path) -> None:
    current_path = tmp_path / "reading.json"
    current_path.write_text(
        json.dumps(
            {
                "schema_version": 1,
                "generado": "2026-12-29",
                "products": {
                    "cuenta_digital": {
                        "institucion": "Banco Uno",
                        "producto": "Cuenta Digital a la vista",
                        "url": "https://bank.test/page",
                        "published": False,
                        "reason_codes": ["link_only"],
                        "detail": None,
                    }
                },
            }
        ),
        encoding="utf-8",
    )
    report_path = tmp_path / "drops.md"
    drops_path = tmp_path / "drops.json"
    result = runner.invoke(
        cli.app,
        [
            "report-savings-rate-drops",
            "--current-reading",
            str(current_path),
            "--output",
            str(report_path),
            "--drops",
            str(drops_path),
        ],
    )
    assert result.exit_code == 0, result.output
    assert json.loads(drops_path.read_text(encoding="utf-8"))["drops"] == []


def test_workflow_is_daily_and_reports_drops_without_blocking_publish() -> None:
    text = (REPO_ROOT / ".github" / "workflows" / "read-savings-rates.yml").read_text(
        encoding="utf-8"
    )
    workflow = yaml.safe_load(text)
    trigger = workflow.get("on", workflow.get(True))
    assert trigger == {"workflow_dispatch": None, "schedule": [{"cron": "17 14 * * *"}]}
    assert workflow["permissions"] == {"contents": "read", "actions": "read"}
    jobs = workflow["jobs"]
    assert set(jobs) == {"gate", "read", "publish", "report-drops"}
    publish = jobs["publish"]
    report = jobs["report-drops"]
    assert publish["needs"] == "read"
    assert report["needs"] == "read"
    assert "report-drops" not in str(publish.get("needs"))
    assert report["permissions"] == {"contents": "read", "issues": "write"}
    assert "github.ref == 'refs/heads/main'" in report["if"]
    assert "github.event.repository.fork == false" in report["if"]
    assert "continue-on-error" not in text
    assert "bash scripts/drop_issue.sh artifact" in text
    script = (REPO_ROOT / "scripts" / "drop_issue.sh").read_text(encoding="utf-8")
    assert "--body-file" in script
    assert DROP_ISSUE_LABEL in script
    assert "gh issue comment" not in script
    assert "gh issue create" in script
    assert "gh issue edit" in script
    assert "gh issue close" in script
    assert "reading.json" in text
    assert "drops.md" in text
    assert "drops.json" in text
    # Untrusted report text must not be interpolated into the shell.
    assert '--body "' not in text
    assert "--body '" not in text
    assert "${{ steps." not in text or "drops.md" in text


def _evaluation(reason: str, detail: str) -> ProductEvaluation:
    return ProductEvaluation(
        "p",
        "i",
        SavingsRateStatus.HIDDEN,
        (reason,),
        None,
        None,
        None,
        None,
        detail=detail,
    )


def test_removed_product_and_page_text_stay_out_of_the_report() -> None:
    gone = DroppedProduct("gone", "Banco", "Retirado", "https://bank.test", "hidden", "x", None)
    assert (
        compare_savings_rate_drops(
            previous_readings={}, previous_drops=(gone,), current_readings={}, first_run=False
        )
        == ()
    )
    changed = _evaluation("context_changed", "@someone texto de la pagina")
    assert public_detail(changed) is None
    robots = _evaluation("robots_disallowed", "robots.txt unavailable:\nHTTP 403")
    assert public_detail(robots) == "robots.txt unavailable: HTTP 403"
