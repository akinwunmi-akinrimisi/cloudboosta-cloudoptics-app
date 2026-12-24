"""The wording validator and the template text (plan Task 26; ADR-023 §10.4, A9).

Each rejection test alters valid, pack-derived text in one way and expects the validator to
refuse it with the matching problem code. Template text always passes, on three packs."""

from __future__ import annotations

from dataclasses import replace
from decimal import Decimal
from typing import Any

import pytest
from test_report_pack import _pack, _plan, _recommended, _with_options

from cloudoptics.costmap.deploy.breakeven import BreakEven, Crossing
from cloudoptics.costmap.deploy.payback import PaybackRange
from cloudoptics.costmap.moves.catalogue import load_moves
from cloudoptics.costmap.options.catalogue import load_catalogue
from cloudoptics.costmap.report.copy import BANNED_WORDS, NOTHING_TO_RECOMMEND, template_text
from cloudoptics.costmap.report.labels import LabelMap, make_labels
from cloudoptics.costmap.report.pack import Pack, build_pack
from cloudoptics.costmap.report.validate import Verdict, validate

PID = "P-web-service-1-ecs_fargate-x86-64"
PENDING = "P-database-1-aurora_serverless"
LISTED = "P-web-service-1-M13"
WHY = f"why:{PID}"
SAVING = "$116 to $120 a month, likely $118"
PAYBACK = "1.5 to 6.0 months, likely 3.2 months"
EFFORT = "about 10 engineer-days (5 to 20), our estimate"
LABELS = LabelMap(
    by_id={"w-a": "web service 1", "w-b": "database 1"},
    legend=(("database 1", "w-b"), ("web service 1", "w-a")),
)


def pack(real_names: bool = False) -> Pack:
    """A small customer pack: one approved recommended option, one being checked and one
    listed move."""
    return Pack(
        facts={
            "F-gate-eps": "4%",
            "F-cost-web-service-1": "$412.50",
            "F-cost-database-1": "$1",
            "F-profile-web-service-1-req-month": "1,230,000",
            "F-profile-web-service-1-weekend-ratio": "30% more at weekends",
            "F-profile-web-service-1-cpu-avg": "37%",
            "F-breakeven-web-service-1-ecs_fargate-x86-64": {
                "state": "crossings",
                "crossings": [
                    {
                        "times_today": "2.5",
                        "text": "2.5 times today's traffic",
                        "alt_cheaper_above": False,
                    }
                ],
            },
            "F-couldnt-scaling-settings": "scaling_settings",
        },
        items={
            PID: {
                "kind": "option",
                "item_id": "ecs_fargate/x86_64",
                "option": "ecs_fargate",
                "variant": "x86_64",
                "status": "recommended",
                "title": "Amazon ECS on AWS Fargate",
                "move": "M24",
                "saving_month": {"p10": "$116", "p50": "$118", "p90": "$120", "text": SAVING},
                "payback": {
                    "p10": "1.5 months",
                    "p50": "3.2 months",
                    "p90": "6.0 months",
                    "text": PAYBACK,
                },
                "effort_days": {"low": "5", "likely": "10", "high": "20", "text": EFFORT},
                "confidence": "medium",
                "vetoes": ["V-PAYLOAD"],
            },
            PENDING: {"item_id": "aurora_serverless", "status": "being_checked"},
            LISTED: {
                "kind": "move",
                "item_id": "M13",
                "move": "M13",
                "status": "listed",
                "title": "Scale on target tracking, with warmup",
                "saving_month": {
                    "p10": "$5.00",
                    "p50": "$7.00",
                    "p90": "$9.00",
                    "text": "$5.00 to $9.00 a month, likely $7.00",
                },
            },
        },
        sections=("summary", WHY),
        labels=LABELS,
        real_names=real_names,
    )


def why() -> str:
    return template_text(WHY, pack())


def problems(text: str, section: str = WHY, **kw: Any) -> tuple[str, ...]:
    v = validate(text, pack(), section, **kw)
    assert v.ok is (not v.problems)
    return v.problems


def test_template_why_reads_and_validates() -> None:
    text = why()
    assert text == (
        f"We recommend moving [[web service 1]] to Amazon ECS on AWS Fargate [{PID}]. "
        f"This could save {SAVING} [{PID}]. "
        "Today this part costs $412.50 a month [F-cost-web-service-1]. "
        "It handles 1,230,000 requests a month [F-profile-web-service-1-req-month]. "
        "Its traffic is 30% more at weekends [F-profile-web-service-1-weekend-ratio]. "
        "Its servers use 37% of their CPU on average [F-profile-web-service-1-cpu-avg]. "
        "The move stops being cheaper than today above 2.5 times today's traffic "
        "[F-breakeven-web-service-1-ecs_fargate-x86-64]. "
        f"The one-off cost of moving pays back in {PAYBACK} [{PID}]. "
        f"Moving takes {EFFORT} [{PID}]. "
        f"We have medium confidence in this estimate [{PID}]."
    )
    assert validate(text, pack(), WHY) == Verdict(True, ())


def test_template_summary_names_pending_without_numbers() -> None:
    text = template_text("summary", pack())
    assert text == (
        "Our model of how this application runs today differs from its bill by 4% "
        "[F-gate-eps]. A recommendation for [[database 1]] is being checked by Cloudboosta "
        f"[{PENDING}]. For [[web service 1]], we recommend moving to Amazon ECS on AWS Fargate "
        f"[{PID}]. This could save {SAVING} [{PID}]. Some things we couldn't see are listed "
        "under What we couldn't see "
        "[F-couldnt-scaling-settings]."
    )
    assert validate(text, pack(), "summary").ok


def test_template_summary_with_nothing_to_recommend() -> None:
    p = replace(pack(), items={LISTED: pack().items[LISTED]}, sections=("summary",))
    text = template_text("summary", p)
    assert NOTHING_TO_RECOMMEND in text
    assert validate(text, p, "summary").ok


def test_template_unknown_section_raises() -> None:
    with pytest.raises(KeyError):
        template_text("why:P-nothing", pack())


# --- One test per problem class ----------------------------------------------------------------


def test_altered_money_rejected() -> None:
    assert problems(why().replace("$412.50", "$412.60")) == ("number_not_in_pack",)
    assert problems(why().replace(SAVING, SAVING.replace("$120", "$125"))) == (
        "number_not_in_pack",
    )


def test_altered_percentile_rejected() -> None:
    """P10, P50 and P90 are quoted only whole: a likely value swapped for the low one, or one
    end of the range on its own, fails."""
    assert problems(why().replace("likely $118", "likely $116", 1)) == ("number_not_in_pack",)
    lone = why().replace(f"could save {SAVING}", "could save $118")
    assert problems(lone) == ("number_not_in_pack",)


def test_altered_break_even_rejected() -> None:
    altered = why().replace("2.5 times today's traffic", "3 times today's traffic")
    assert problems(altered) == ("number_not_in_pack",)


def test_altered_effort_rejected() -> None:
    assert problems(why().replace("(5 to 20)", "(5 to 25)")) == ("number_not_in_pack",)


def test_altered_payback_rejected() -> None:
    assert problems(why().replace("likely 3.2 months", "likely 3.0 months")) == (
        "number_not_in_pack",
    )


def test_number_from_another_fact_rejected() -> None:
    """A number of the pack, cited from the wrong fact, fails: the number must be in what the
    sentence cites."""
    text = "[[web service 1]] costs 37% a month today [F-cost-web-service-1]."
    assert problems(text, "summary") == ("number_not_in_pack",)


def test_digit_boundaries() -> None:
    """``$1`` (database 1's cost) never covers ``$11`` or ``$1.50``."""
    ok = "It costs $1 a month today [F-cost-database-1]."
    assert problems(ok, "summary") == ()
    for bad in ("$11", "$1.50", "$1,000"):
        assert problems(ok.replace("$1 ", f"{bad} "), "summary") == ("number_not_in_pack",), bad
    # A bare count never becomes money, nor one of its digits a decimal of another.
    req = "It handles {} requests a month [F-profile-web-service-1-req-month]."
    assert problems(req.format("1,230,000"), "summary") == ()
    for bad in ("$1,230,000", "1,230,000.5", "1,230,0001"):
        assert problems(req.format(bad), "summary") == ("number_not_in_pack",), bad


def test_unknown_fact_id_rejected() -> None:
    text = why().replace("[F-cost-web-service-1]", "[F-cost-web-service-9]")
    assert "unknown_id" in problems(text)
    assert problems(why() + " It is quiet at night [F-profile-made-up].") == ("unknown_id",)


def test_uncited_number_rejected() -> None:
    text = why().replace(" [F-cost-web-service-1]", "")
    assert problems(text) == ("uncited_number",)
    assert problems("It saves twice as much.", "summary") == ("uncited_number",)
    assert problems(f"It could save three times more [{PID}].", WHY) == ("number_not_in_pack",)


def test_unknown_option_veto_move_rejected() -> None:
    base = why()
    for word in ("lambda_magic", "M99", "V-NOT-REAL"):
        assert problems(f"{base} We also checked {word} [{PID}].") == ("unknown_plan_id",), word
    for word in ("ecs_fargate", "x86_64", "M24", "V-PAYLOAD", "M13"):
        assert problems(f"{base} We also checked {word} [{PID}].") == (), word


def test_real_name_leak_rejected_when_redacted() -> None:
    base = why()
    names = ("checkout-prod-alb", "w-0123456789abcdef", "111122223333")
    leaks = (
        "It sits behind checkout-prod-alb.",
        "Its ARN is arn:aws:elasticloadbalancing:us-east-1:1:loadbalancer/app/x/1.",
        "It is w-0123456789abcdef.",
        "It is aws:111122223333:us-east-1:asg:shop.",
        "Its instance i-0abc12345def67890 is busy.",
        "Write to ops@example.com.",
        "See https://example.com.",
        "It sits behind CHECKOUT-PROD-ALB.",
    )
    for leak in leaks:
        assert "name_leak" in problems(f"{base} {leak}", forbidden=names), leak
    # A name inside a longer word is no leak, nor a short one ("to" and "It" are words of it).
    assert problems(base, forbidden=("ice", "ws", "to", "It")) == ()
    # Real names allowed or not, the model's text never carries one (they are restored after).
    v = validate(f"{base} It sits behind checkout-prod-alb.", pack(True), WHY, forbidden=names)
    assert v.problems == ("name_leak",)


def test_unknown_label_rejected() -> None:
    assert problems(why().replace("moving [[web service 1]]", "moving [[web service 2]]")) == (
        "unknown_label",
    )
    # A label outside its marker leaves its number bare: rejected.
    assert problems(why().replace("Today this part costs", "Today web service 1 costs")) == (
        "number_not_in_pack",
    )


def test_pending_item_never_numbered() -> None:
    for text in (
        f"[[database 1]] could save $116 to $120 a month, likely $118 [{PENDING}][{PID}].",
        f"A change for [[database 1]] saves twice as much [{PENDING}].",
        f"[[database 1]] costs $1 a month today [{PENDING}][F-cost-database-1].",
    ):
        assert "pending_with_number" in problems(text, "summary"), text
    ok = f"A recommendation for [[database 1]] is being checked by Cloudboosta [{PENDING}]."
    assert problems(ok, "summary") == ()


@pytest.mark.parametrize("word", [*BANNED_WORDS, "monte carlo", "p50", "Finops"])
def test_banned_word_rejected(word: str) -> None:
    assert "banned_word" in problems(f"{why()} This uses {word} [{PID}].")
    assert "banned_word" not in problems(f"{why()} This uses nothing odd [{PID}].")


def test_why_must_cite_its_item_and_sections_must_exist() -> None:
    text = "[[web service 1]] costs $412.50 a month today [F-cost-web-service-1]."
    assert problems(text) == ("missing_own_citation",)
    assert problems(text, "why:P-other") == ("unknown_section", "missing_own_citation")
    assert problems("", "summary") == ("empty",)
    assert problems("Plain words. " * 600, "summary") == ("too_long",)


def test_titles_and_banned_words_in_catalogues() -> None:
    """Template text quotes catalogue titles: none holds a banned word."""
    titles = [o.title for o in load_catalogue().options.values()]
    titles += [m.title for m in load_moves().moves.values()]
    assert titles
    for title in titles:
        assert not validate(title, pack(), "summary").problems.count("banned_word"), title


# --- Template text validates on three packs from the planner ---------------------------------


def _rich_pack() -> Pack:
    """An approved option with payback, effort and a break-even, and a pending variant."""
    plan, contexts = _plan()
    rec = _recommended(plan)
    payback = PaybackRange(Decimal("1.5"), Decimal("3.25"), Decimal(6), Decimal(0))
    be = BreakEven(
        crossings=(Crossing(2.5, False), Crossing(7.0, True)),
        always_cheaper=None,
        vetoed=(),
        margin_k1=Decimal(10),
        curve=(),
        computed=True,
        crossed=True,
    )
    approved = replace(rec, payback=payback, effort_days=(5.0, 10.0, 20.0), break_even=be)
    pending = replace(rec, variant="arm64", payback=payback, effort_days=(5.0, 10.0, 20.0))
    plan = _with_options(plan, rec.workload_id, (approved, pending))
    labels = make_labels([c.workload for c in contexts], {})
    return build_pack(
        plan, contexts, labels, real_names=False, visible=lambda e: e.variant == "x86_64"
    )


@pytest.mark.parametrize("which", ["shown", "pending", "rich"])
def test_template_text_always_validates(which: str) -> None:
    p = {"shown": lambda: _pack(True)[1], "pending": lambda: _pack(False)[1], "rich": _rich_pack}[
        which
    ]()
    assert p.sections
    for section in p.sections:
        text = template_text(section, p)
        v = validate(text, p, section)
        assert v.ok, (section, v.problems, text)
    if which == "rich":
        why_text = template_text(next(s for s in p.sections if s.startswith("why:")), p)
        assert "pays back in 1.5 to 6.0 months, likely 3.2 months" in why_text
        assert "The move is cheaper than today above 7 times today's traffic" in why_text


# --- Fix round 1: numbers only as cited pack strings (allow-list) -----------------------------

ATTACK_WORDS = (
    "sixty",
    "seventeen",
    "zero",
    "one change",
    "a quarter",
    "tenfold",
    "ten-fold",
    "Seventy-five",
    "hundreds",
    "a dozen",
    "half",
    "thrice",
    "double",
    "first",
    "the second",
    "twentieth",
    "per cent",
    "percent",
    "XII",
    "nought",
    "a score of",
    "a couple of",
    "a pair of",
    "a fortnight of",
    "a grand of",
    "a brace of",
    "a mil of",
    "couples of",
)
UNICODE_NUMBERS = ("\u2075\u2070", "\u00bd", "\u2461", "\u216b", "\u0665", "\uff15", "\u4e00")


@pytest.mark.parametrize("word", ATTACK_WORDS)
def test_number_words_rejected(word: str) -> None:
    """Any number word left once the cited pack strings are taken out fails, cited or not."""
    assert problems(f"{why()} It could save {word} servers [{PID}].") == ("number_not_in_pack",)
    assert problems(f"It could save {word} servers.", "summary") == ("uncited_number",)


@pytest.mark.parametrize("chars", UNICODE_NUMBERS)
def test_unicode_numbers_rejected(chars: str) -> None:
    """Superscripts, fractions, circled and Roman numerals, other scripts' digits: anything
    Unicode counts as numeric."""
    text = f"{why()} It could save {chars} servers [{PID}]."
    assert "number_not_in_pack" in problems(text), ascii(chars)
    assert "uncited_number" in problems(f"It could save {chars} servers.", "summary")


def test_one_and_first_only_in_one_off() -> None:
    """The word "one" passes only in "one-off"; "first" never (ADR-023 §10.4)."""
    assert problems(f"{why()} The one-off cost is ours to estimate [{PID}].") == ()
    for bad in ("one", "One", "no one", "first", "First"):
        text = f"{why()} {bad} part is quiet [{PID}]."
        assert problems(text) == ("number_not_in_pack",), bad
    # Words that only hold a number word inside them pass.
    ok = "Someone often has to scaffold it, and none of it is done [{}]."
    assert problems(f"{why()} {ok.format(PID)}") == ()


def test_quoted_string_ends_on_a_boundary() -> None:
    """A cited pack string must stand alone: no letter, digit, decimal or per cent sign runs
    on from it, nor a sign or symbol before it."""
    req = "It handles {} requests a month [F-profile-web-service-1-req-month]."
    for bad in (
        "1,230,000k",
        "1,230,000x",
        "1,230,000%",
        "-1,230,000",
        "+1,230,000",
        "\u00a31,230,000",
        "x1,230,000",
    ):
        assert problems(req.format(bad), "summary") == ("number_not_in_pack",), bad
    assert problems(why().replace(f"{SAVING} [", f"{SAVING}x [")) == ("number_not_in_pack",)
    assert problems(why().replace("$412.50 a", "$412.50k a")) == ("number_not_in_pack",)
    # A pack string's own ending is its own: "30% more at weekends" then a full stop.
    assert problems(req.format("1,230,000") + " It is busy.", "summary") == ()


def test_odd_characters_rejected() -> None:
    """Text outside plain English punctuation fails: a Cyrillic "s" can't hide "sixty"."""
    assert "unexpected_character" in problems(f"{why()} It could save \u0455ixty [{PID}].")
    assert problems(f"{why()} It could save a few % more [{PID}].") == ("number_not_in_pack",)
    typographic = f"{why()} It\u2019s \u201cours\u201d \u2013 our estimate\u2026 [{PID}]."
    assert problems(typographic) == ()


def test_pending_label_sentence_never_numbered() -> None:
    """A sentence naming a part with an item being checked holds no number, whatever it
    cites (review #187: this passed)."""
    for text in (
        "[[database 1]] could save $412.50 a month [F-cost-web-service-1].",
        "[[database 1]] costs $1 a month today [F-cost-database-1].",
        "[[database 1]] could save seventeen dollars a month [F-cost-database-1].",
        f"[[database 1]] could save {SAVING} [{PID}].",
    ):
        assert "pending_with_number" in problems(text, "summary"), text
    ok = f"A recommendation for [[database 1]] is being checked by Cloudboosta [{PENDING}]."
    assert problems(ok, "summary") == ()
    # Citing a pending item without naming its part: still no number.
    for text in (
        f"It could save {SAVING} [{PENDING}][{PID}].",
        f"It saves twice that [{PENDING}].",
    ):
        assert problems(text, "summary") == ("pending_with_number",), text
    # Another item's title is a name, not a number: it may stand in such a sentence.
    ec2 = "P-database-1-ec2_on_demand"
    title = "Amazon EC2 On-Demand (with a Spot purchase variant)"
    p = pack()
    item = {"kind": "option", "item_id": "ec2_on_demand", "option": "ec2_on_demand"}
    p = replace(p, items={**p.items, ec2: {**item, "status": "recommended", "title": title}})
    named = f"We recommend moving [[database 1]] to {title} [{ec2}]."
    assert validate(named, p, "summary").problems == ()
    assert "pending_with_number" in validate(named.replace("EC2", "EC3"), p, "summary").problems


def test_named_part_quotes_only_its_own_facts() -> None:
    """With a part named, every cited fact or item must be about that part."""
    own = "[[web service 1]] costs $412.50 a month today [F-cost-web-service-1]."
    assert problems(own, "summary") == ()
    for text in (
        "[[web service 1]] costs $1 a month today [F-cost-database-1].",
        "[[web service 1]] differs from its bill by 4% [F-gate-eps].",
        f"[[web service 1]] is quiet [{PENDING}].",
    ):
        assert "wrong_label" in problems(text, "summary"), text
    # Two parts named: facts of either may be cited.
    both = "[[web service 1]] calls [[database 1]] [F-cost-web-service-1][F-cost-database-1]."
    assert problems(both, "summary") == ()
    # The limit (ADR-023 §10.4): the right figure with the wrong verb still passes.
    wrong_verb = "[[web service 1]] could save $412.50 a month [F-cost-web-service-1]."
    assert problems(wrong_verb, "summary") == ()


def test_label_of() -> None:
    from cloudoptics.costmap.report.copy import label_of

    p = pack()
    assert label_of("F-cost-web-service-1", p) == "web service 1"
    assert label_of("F-profile-web-service-1-cpu-avg", p) == "web service 1"
    assert label_of("F-breakeven-web-service-1-ecs_fargate-x86-64", p) == "web service 1"
    assert label_of(PID, p) == "web service 1"
    assert label_of(PENDING, p) == "database 1"
    for whole in ("F-gate-eps", "F-couldnt-scaling-settings", "F-price-ec2", "F-answer-x"):
        assert label_of(whole, p) is None, whole
    assert label_of("F-cost-web-service-10", p) is None
    assert label_of("P-web-service-10-x", p) is None


@pytest.mark.parametrize(
    "leak",
    [
        "See console.aws.amazon.com/ec2 for it.",
        "It serves shop.example.io now.",
        "It serves acme.co.uk now.",
        "It serves acme dot com now.",
        "It serves ACME.COM now.",
    ],
)
def test_web_addresses_without_scheme_rejected(leak: str) -> None:
    assert "name_leak" in problems(f"{why()} {leak}")


def test_ordinary_dots_are_no_web_address() -> None:
    assert "name_leak" not in problems(f"{why()} It is cheap, e.g. at night [{PID}].")


# --- Fix round 2: fewer false rejections -----------------------------------------------------


def test_aws_names_with_digits_pass_standalone() -> None:
    """Product and architecture names (ADR-023 §10.4) pass as whole words; near misses don't."""
    ok = (
        "It runs on EC2 and S3, on Graviton2, Graviton3 or Graviton4, on arm64 or x86, "
        f"over IPv4 and IPv6, like Aurora Serverless v2 [{PID}]."
    )
    assert problems(f"{why()} {ok}") == ()
    for bad in (
        "EC3",
        "S4",
        "Graviton5",
        "EC2s",
        "AEC2",
        "EC2-x",
        "ec2",
        "ipv4",
        "2S3",
        "v2",
        "Serverless v3",
        "IPv5",
        "x87",
    ):
        assert problems(f"{why()} It runs on {bad} [{PID}].") == ("number_not_in_pack",), bad


def test_spacing_and_hyphen_variants_normalised() -> None:
    for text in ("It is\tquiet", "The one\u2011off cost is ours", "It is\u202fquiet"):
        assert problems(f"{why()} {text} [{PID}].") == (), ascii(text)


def test_latin1_letters_and_signs_pass_without_digits() -> None:
    assert problems(f"{why()} The caf\u00e9 is na\u00efve \u2248 calm \u00d7 quiet [{PID}].") == ()
    # A digit beside one is still a number, and a quoted string must not touch one.
    for bad in ("\u00d72", "\u2248 2", "caf\u00e92"):
        assert problems(f"{why()} It is {bad} [{PID}].") == ("number_not_in_pack",), ascii(bad)
    for sign in ("\u00d7", "\u2248"):
        cost = why().replace("costs $412.50 a", f"costs $412.50{sign} a")
        assert problems(cost) == ("number_not_in_pack",), ascii(sign)
        cost = why().replace("costs $412.50 a", f"costs {sign}$412.50 a")
        assert problems(cost) == ("number_not_in_pack",), ascii(sign)
    assert problems(f"{why()} It is \u00f7 calm [{PID}].") == ("unexpected_character",)


@pytest.mark.parametrize(
    "after",
    [
        " k",
        " K",
        " M",
        " m",
        " B",
        " bn",
        " mn",
        " mm",
        " tn",
        "\u00a0k",
        "\tk",
        "  k",
        # Round 4: any case, punctuation between, and abbreviations.
        " Bn",
        " BN",
        " Mn",
        " MN",
        " Tn",
        " TN",
        " T",
        " t",
        " (k)",
        " 'k'",
        ' "k"',
        " [k]",
        "-k",
        ", k",
        " \u2014 k",
        " \u2013 k",
        " \u2018k\u2019",
        " \u201ck\u201d",
        " thou",
        " bil",
        " mil",
        " mill",
        " kilo",
        " kUSD",
        "k USD",
        " MUSD",
        " keur",
    ],
)
def test_magnitude_after_a_quote_rejected(after: str) -> None:
    """ "$412.50 k" would read as $412,500: a magnitude after a quoted string, after any
    spacing, means the string was not quoted as it stands (review #187 fix round 3)."""
    text = why().replace("costs $412.50 a", f"costs $412.50{after} a")
    assert problems(text) == ("number_not_in_pack",), ascii(after)
    # Also with the citation between the figure and the magnitude.
    cited = f"It costs $412.50 [F-cost-web-service-1]{after}."
    assert problems(cited, "summary") == ("number_not_in_pack",), ascii(after)


def test_words_after_a_quote_pass() -> None:
    """Only a magnitude on its own is refused: ordinary words that start with one pass."""
    for word in (
        "more",
        "be",
        "monthly",
        "by",
        "kept",
        "mostly",
        "before",
        "but",
        "making",
        "meaning",
        "to",
        "through",
        "then",
        "this",
        "(our estimate)",
        ", then",
        "- to",
    ):
        text = why().replace("costs $412.50 a month", f"costs $412.50 {word} now")
        assert problems(text) == (), word
    assert problems(f"{why()} I'm sure it is quiet [{PID}].") == ()
    # The check is tied to the quote: a lone letter elsewhere in the sentence is no magnitude.
    assert problems(f"{why()} Plan B is to wait, and M is a letter [{PID}].") == ()
