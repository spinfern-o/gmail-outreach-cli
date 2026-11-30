import csv
import json

from typer.testing import CliRunner

from companyscout import db, gmail
from companyscout.cli import app

RESUME = ("Test Candidate. University of Michigan. FinDash: JavaScript, Node.js, Claude API — reads invoices and checks "
          "each number against its own arithmetic. declutter: Swift, PyTorch, YOLO11, FastAPI. Michigan Dining: student worker.")


def test_full_workflow_through_the_cli(home):
    runner = CliRunner()

    def run(*args, ok=True, input=None):
        result = runner.invoke(app, list(args), input=input)
        assert (result.exit_code == 0) is ok, f"{args}: {result.output}\n{result.exception!r}"
        return result.output

    resume = home / "resume.txt"
    resume.write_text(RESUME)
    run("init")
    assert "Michigan Dining" not in run("profile", "import", str(resume)) and "FinDash" in run("profile", "show")
    assert "3" in run("discover", "--limit", "3")
    run("research", "--all")
    listing = run("companies", "--size", "15:300", "--stable")
    assert "Ledgerline" in listing and "Graspworks" in listing
    assert "Graspworks" not in run("companies", "--industry", "fintech")
    run("shortlist", "add", "1")
    assert "Ledgerline" in run("shortlist") and "Graspworks" not in run("shortlist")
    assert "Dana Reyes" in run("company", "1")
    run("news", "refresh", "--shortlist")
    run("news", "--shortlist")
    run("memory", "search", "invoice processing")
    run("generate", "--shortlist")
    assert "reviewed" in run("drafts")
    assert "verified" in run("approve", "1", ok=False)            # no verified address yet
    run("contact", "verify", "1", "--email", "dana@ledgerline.example", "--yes")
    run("approve", "1")
    assert "draft-only" in run("send", "--approved", "--limit", "5")
    assert gmail.MockGmail().box("sent") == [] and len(gmail.MockGmail().box("draft")) == 1
    run("config", "live_sending", "true")
    run("pause")
    assert "paused" in run("send", "--approved", "--yes", ok=False)
    run("resume")
    assert "sent" in run("send", "--approved", "--limit", "5", "--yes")
    (message,) = gmail.MockGmail().box("sent")
    assert message["to"] == "dana@ledgerline.example"
    gmail.MockGmail().add_reply(message["threadId"], "dana@ledgerline.example", "Happy to talk, send me your availability.")
    assert "reply" in run("inbox") and "dana@ledgerline.example" in run("replies")
    assert "replied" in run("pipeline")
    assert "1" in run("stats")
    run("followups")
    run("export", str(home / "companies.csv"))
    rows = list(csv.DictReader((home / "companies.csv").open()))
    assert {r["name"] for r in rows} >= {"Ledgerline", "Graspworks"} and rows[0]["employee_source"]
    run("export", str(home / "companies.json"))
    assert len(json.loads((home / "companies.json").read_text())) == 3
    run("doctor")
    run("monitor", "status")
    s = db.connect()
    assert s.query(db.Company).filter_by(state="replied").one().name == "Ledgerline"
    s.close()


def test_review_lets_the_user_edit_then_requires_fresh_approval(home, monkeypatch):
    from companyscout import cli
    runner = CliRunner()
    resume = home / "resume.txt"
    resume.write_text(RESUME)
    for args in (["init"], ["profile", "import", str(resume)], ["discover", "--limit", "3"], ["research", "--all"],
                 ["shortlist", "add", "1"], ["contact", "verify", "1", "--email", "dana@ledgerline.example", "--yes"],
                 ["generate", "--shortlist"], ["approve", "1"]):
        assert runner.invoke(app, args).exit_code == 0, args
    monkeypatch.setattr(cli, "open_editor", lambda text, **kw: text.replace("Thank you for reading", "Thanks for your time"))
    out = runner.invoke(app, ["review", "--all"], input="e\nq\n").output
    assert "approval cleared" in out
    s = db.connect()
    d = s.query(db.Draft).one()
    assert d.approved_hash is None and "Thanks for your time" in d.body and d.status in ("drafted", "reviewed")
    s.close()


def test_gmail_draft_puts_company_name_in_to_when_no_verified_address(home):
    runner = CliRunner()
    resume = home / "resume.txt"
    resume.write_text(RESUME)
    pdf = home / "Resume.pdf"
    pdf.write_bytes(b"%PDF-1.4")
    for args in (["init"], ["profile", "import", str(resume)], ["discover", "--limit", "3"], ["research", "--all"],
                 ["shortlist", "add", "1"], ["generate", "1"], ["config", "attachment", str(pdf)]):
        assert runner.invoke(app, args).exit_code == 0, args
    name = db.connect().get(db.Company, 1).name
    out = runner.invoke(app, ["gmail", "draft", "1"]).output
    assert f"To: {name}" in out
    drafts = gmail.MockGmail().box("draft")
    assert len(drafts) == 1 and drafts[0]["to"] == name and drafts[0]["attachments"] == ["Resume.pdf"]
    assert gmail.MockGmail().box("sent") == []
    assert "already finished" in runner.invoke(app, ["gmail", "draft", "1"]).output
    s = db.connect()
    assert (s.query(db.Draft).one().status, s.get(db.Company, 1).state) == ("finished", "finished")
    assert "No drafts waiting" in runner.invoke(app, ["review"]).output
    assert "Finished" in runner.invoke(app, ["stats"]).output

    # he sends it by hand from Gmail; `gmail check` picks it up and then tracks replies on that thread
    client = gmail.MockGmail()
    d = s.query(db.Draft).one()
    sent = client.send(gmail.build_message("L", client.address, "cto@ledgerline.example", d.subject, d.body, "<hand@x>"))
    out = runner.invoke(app, ["gmail", "check"]).output
    assert "cto@ledgerline.example" in out and "0 new replies" in out
    s = db.connect()
    assert (s.get(db.Company, 1).state, s.query(db.Draft).one().status) == ("sent", "sent")
    assert s.get(db.Company, 1).contacts[0].email_status == "user_verified"
    gmail.MockGmail().add_reply(sent["threadId"], "cto@ledgerline.example", "Happy to talk, send me times.")
    assert "1 new reply" in runner.invoke(app, ["gmail", "check"]).output


def test_gmail_draft_valid_and_invalid_split_open_drafts_by_verified_email(home):
    runner = CliRunner()
    resume = home / "resume.txt"
    resume.write_text(RESUME)
    for args in (["init"], ["profile", "import", str(resume)], ["discover", "--limit", "3"], ["research", "--all"],
                 ["contact", "verify", "1", "--email", "dana@ledgerline.example", "--yes"], ["generate", "1", "2"]):
        assert runner.invoke(app, args).exit_code == 0, args
    assert runner.invoke(app, ["gmail", "draft"]).exit_code == 1            # needs ids or a flag
    assert runner.invoke(app, ["gmail", "draft", "1", "--valid"]).exit_code == 1

    out = runner.invoke(app, ["gmail", "draft", "--invalid", "--limit", "0"]).output
    assert [d["to"] for d in gmail.MockGmail().box("draft")] == [db.connect().get(db.Company, 2).name], out
    assert runner.invoke(app, ["gmail", "draft", "--valid", "--limit", "0"]).exit_code == 0
    assert [d["to"] for d in gmail.MockGmail().box("draft")][1:] == ["dana@ledgerline.example"]
    assert "No open drafts or undrafted" in runner.invoke(app, ["gmail", "draft", "--valid", "--limit", "0"]).output
    assert gmail.MockGmail().box("sent") == []


def test_gmail_draft_never_puts_a_second_first_email_in_drafts(home):
    runner = CliRunner()
    resume = home / "resume.txt"
    resume.write_text(RESUME)
    for args in (["init"], ["profile", "import", str(resume)], ["discover", "--limit", "3"], ["research", "--all"],
                 ["generate", "1"], ["gmail", "draft", "1"], ["generate", "1"]):   # regenerate after it went to Gmail
        assert runner.invoke(app, args).exit_code == 0, args
    out = runner.invoke(app, ["gmail", "draft", "--invalid", "--limit", "0"]).output
    assert "already in Gmail Drafts" in out and len(gmail.MockGmail().box("draft")) == 1, out


def test_gmail_draft_valid_writes_drafts_for_undrafted_companies_then_puts_them_in_gmail(home):
    runner = CliRunner()
    resume = home / "resume.txt"
    resume.write_text(RESUME)
    for args in (["init"], ["profile", "import", str(resume)], ["discover", "--limit", "3"], ["research", "--all"],
                 ["contact", "verify", "1", "--email", "dana@ledgerline.example", "--yes"]):
        assert runner.invoke(app, args).exit_code == 0, args
    out = runner.invoke(app, ["gmail", "draft", "--valid"]).output            # no `generate` first
    assert [d["to"] for d in gmail.MockGmail().box("draft")] == ["dana@ledgerline.example"], out
    out = runner.invoke(app, ["gmail", "draft", "--invalid", "--limit", "1"]).output
    s = db.connect()
    assert len(gmail.MockGmail().box("draft")) == 2 and s.query(db.Draft).filter_by(kind="initial").count() == 2, out
    assert {d.status for d in s.query(db.Draft)} == {"finished"} and gmail.MockGmail().box("sent") == []
    out = runner.invoke(app, ["gmail", "draft", "--valid"]).output            # nothing left; never redrafts company 1
    assert "No open drafts or undrafted" in out and len(gmail.MockGmail().box("draft")) == 2


def _setup_one_valid(home):
    runner = CliRunner()
    resume = home / "resume.txt"
    resume.write_text(RESUME)
    for args in (["init"], ["profile", "import", str(resume)], ["discover", "--limit", "3"], ["research", "--all"],
                 ["contact", "verify", "1", "--email", "dana@ledgerline.example", "--yes"]):
        assert runner.invoke(app, args).exit_code == 0, args
    assert runner.invoke(app, ["gmail", "draft", "--valid"]).exit_code == 0
    assert len(gmail.MockGmail().box("draft")) == 1
    return runner


def test_a_draft_deleted_from_gmail_unsent_is_rewritten_by_the_next_valid_run(home):
    runner = _setup_one_valid(home)
    gmail.MockGmail().delete_drafts()
    out = runner.invoke(app, ["gmail", "draft", "--valid"]).output
    assert "will rewrite" in out and [d["to"] for d in gmail.MockGmail().box("draft")] == ["dana@ledgerline.example"], out
    s = db.connect()
    assert sorted(d.status for d in s.query(db.Draft).filter_by(company_id=1)) == ["finished", "superseded"]
    assert gmail.MockGmail().box("sent") == []


def test_a_draft_sent_by_hand_under_an_edited_subject_is_never_redrafted(home):
    runner = _setup_one_valid(home)
    client = gmail.MockGmail()
    client.delete_drafts()
    client.send(gmail.build_message("Z", client.address, "dana@ledgerline.example", "A subject I rewrote", "hi", "<h@x>"))
    out = runner.invoke(app, ["gmail", "draft", "--valid"]).output
    assert "will rewrite" not in out and gmail.MockGmail().box("draft") == [], out


def test_an_open_draft_written_under_old_rules_is_rewritten_before_upload(home):
    runner = CliRunner()
    resume = home / "resume.txt"
    resume.write_text(RESUME)
    for args in (["init"], ["profile", "import", str(resume)], ["discover", "--limit", "3"], ["research", "--all"],
                 ["contact", "verify", "1", "--email", "dana@ledgerline.example", "--yes"], ["generate", "1"]):
        assert runner.invoke(app, args).exit_code == 0, args
    s = db.connect()
    old_id = s.query(db.Draft).one().id
    db.kv_set(s, f"draft_rules:{old_id}", "older-rules")
    assert runner.invoke(app, ["gmail", "draft", "--valid"]).exit_code == 0
    s = db.connect()
    assert s.get(db.Draft, old_id).status == "superseded" and len(gmail.MockGmail().box("draft")) == 1


def test_a_scheduled_send_in_gmail_is_never_treated_as_deleted(home):
    runner = _setup_one_valid(home)
    client = gmail.MockGmail()
    for m in client.messages:          # the user scheduled the draft in Gmail: it leaves Drafts for Scheduled
        if m["label"] == "draft":
            m["label"] = "scheduled"
    client.path.write_text(json.dumps(client.messages))
    out = runner.invoke(app, ["gmail", "draft", "--valid"]).output
    assert "will rewrite" not in out and gmail.MockGmail().box("draft") == [], out
