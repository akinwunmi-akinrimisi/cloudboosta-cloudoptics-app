"""Every word of the founder weekly review (PRD v2 REV AC5, ADR-038 §6): the email, the app's
review page and the link page read their text from here, so one check covers all three.

Plain words for someone who isn't a cloud specialist. Each term the review may use that such a
reader can't be expected to know is in ``TERMS`` with its meaning, and the review lists the
meaning of every term it used ("Words used in this review"), so no item needs a term the page
doesn't explain. ``tests/test_review_words.py`` renders reviews with every rule's titles and
steps and checks that, and that no word the customer-words standard bans (S45,
``apps/web/scripts/check-bundle-size.mjs`` ``BANNED``) appears. A budget check that is off or
could not finish says "not checked", never "missing" or "fine" (ADR-026).
"""

from __future__ import annotations

import re
from dataclasses import dataclass

# Fixed text -------------------------------------------------------------------------------

INTRO = (
    "Your 15-minute weekly review: what you spent, where this month is heading, your budget "
    "alerts and credits, and at most five things to do."
)
SPEND_TITLE = "Spend last week"
SPEND_NO_TAX = "Tax is not included."
SPEND_NONE_COMPLETE = (
    "Last week's bills are not complete yet, so there is nothing to compare. Your cloud "
    "provider sends each day's bill a day or two late."
)
SPEND_NOTHING_BEFORE = "There was no spend the week before to compare with."
#: One connection whose bills stopped coming (``review.LATE_AFTER``): named, with its newest bill
#: day, and left out of both weeks so the two are compared on the same accounts.
SPEND_LATE = "{account} has no bills after {day}, so its spend is left out of both weeks."
#: Every connection's bills stopped coming: each is named (``SPEND_LATE``), nothing compared.
SPEND_ALL_LATE = "No account's bills are up to date, so there is nothing to compare."
FORECAST_TITLE = "Month-end forecast"
FORECAST_NONE = "No forecast yet: there are no complete days of bills this month."
#: The same late connection in the forecast: its missing days are not counted as no spend.
FORECAST_LATE = "{account} has no bills after {day}, so it is left out of the forecast."
FORECAST_ALL_LATE = "No forecast: no account's bills are up to date."
GUARDRAIL_TITLE = "Budget alerts"
GUARDRAIL_OFF = "Not checked: Cloudoptics is not checking budget alerts for this workspace yet."
GUARDRAIL_NO_AWS = "Not checked: there is no working AWS connection to check yet."
GUARDRAIL_MORE = "The Overview in Cloudoptics says what was read and how to set one up."
CREDITS_NONE = "No credits on your recent bills."
CUT_INTRO = "Your credits end within 90 days. "
ACTIONS_NONE = (
    "Nothing to do this week: there are no open recommendations with a saving. Cloudoptics "
    "looks again after each new bill."
)
WORDS_TITLE = "Words used in this review"
OWNER_NONE = "Owner: no one yet."
STEPS_TITLE = "Steps:"
STEPS_MORE = "More steps are on its page in Cloudoptics."
STEPS_NONE = "Its page in Cloudoptics has the details."
LINK_DONE = "Mark as done"
LINK_NOT_RELEVANT = "Not relevant"
LINK_OPEN = "Open it in Cloudoptics"
LINK_CONSOLE = "Open it in the console"
LINK_CHOOSE_OWNER = "Choose an owner in Cloudoptics"
LINK_MARK_IN_APP = "Mark it in Cloudoptics"
LINK_SETTINGS = "notification settings"
VIEWER_NOTE = "A member or admin of the workspace can mark these as done or not relevant."
FOOTER = (
    "You get this weekly review as a member of {workspace} on Cloudoptics. Turn it off under "
    "Settings, Email notifications, Weekly digest"
)

#: What happened to an action since the review was made, by its state.
STATE = {
    "done": "Marked done.",
    "not_relevant": "Marked not relevant.",
    "closed": "No longer needed: it is gone from your account.",
}

#: The reason kept with the change in the recommendation's history and the audit log.
REASON = {
    ("done", "email"): "Marked done from the weekly review email.",
    ("not_relevant", "email"): "Not relevant (from the weekly review email).",
    ("done", "app"): "Marked done from the weekly review.",
    ("not_relevant", "app"): "Not relevant (from the weekly review).",
}

#: Whether a change can be undone: the recommendation page's words (apps/web
#: pages/Recommendations.tsx ``UNDO``) without "the steps to undo it are below" (the review
#: shows no undo steps; its page in the app does).
UNDO = {
    "reversible": "You can undo this at any time.",
    "with_snapshot": "A backup copy is kept, so it can be restored from that.",
    "irreversible": "This cannot be undone, so check nothing still needs it first.",
}

# The page an email link opens (``review_links``) -------------------------------------------

LINK_PAGE = {
    "ready": (
        "{question}",
        "“{title}” in {workspace}. This link works once, for you only.",
    ),
    "done": ("Marked as done", "“{title}” is marked done. {verify}"),
    "not_relevant": (
        "Marked as not relevant",
        "“{title}” is marked not relevant. It leaves your list, and other kinds of saving come "
        "first in your next reviews.",
    ),
    "used": ("This link was already used", "Each link in a weekly review works once."),
    "expired": (
        "This link has expired",
        "Links in a weekly review work for {days} days. Mark it in Cloudoptics instead.",
    ),
    "changed": (
        "Nothing to change",
        "It was marked done or not relevant, or changed in Cloudoptics, after this email was sent.",
    ),
    "refused": (
        "This link does not work",
        "Sign in to Cloudoptics to see your weekly review.",
    ),
}
QUESTION = {"done": "Mark it as done?", "not_relevant": "Mark it as not relevant?"}
BUTTON = {"done": "Mark as done", "not_relevant": "Mark as not relevant"}
VERIFY = (
    "Cloudoptics checks your account within about three days to confirm the change, and counts "
    "the saving once it is confirmed."
)


# Terms and what they mean ------------------------------------------------------------------


@dataclass(frozen=True)
class Term:
    name: str
    meaning: str
    #: Found in text by this pattern (whole words; acronyms in capitals only).
    pattern: re.Pattern[str]


def _term(name: str, meaning: str, pattern: str | None = None, *, exact: bool = False) -> Term:
    flags = 0 if exact else re.IGNORECASE
    return Term(name, meaning, re.compile(pattern or rf"\b{re.escape(name)}\b", flags))


#: In the order the review lists them.
TERMS: tuple[Term, ...] = (
    _term(
        "Forecast",
        "our estimate of the month's whole bill: the spend so far, plus the average day of the "
        "last week for each day left, plus the monthly charges still to come.",
    ),
    _term(
        "Budget alert",
        "an email AWS sends when your spending passes an amount you set in AWS Budgets: your "
        "early warning before the bill. AWS emails only addresses that are verified for the "
        "account.",
        r"\bbudget (?:alert|action)s?\b",
    ),
    _term(
        "Credits",
        "money your cloud provider gave you to spend, for example from a startup programme. "
        "Your bills are paid from it until it runs out or expires.",
    ),
    _term(
        "Cliff",
        "the first month your bill is no longer paid from credits.",
    ),
    _term(
        "Recommendation",
        "a change Cloudoptics found that lowers your bill.",
        r"\brecommendations?\b",
    ),
    _term(
        "Risk",
        "how likely the change is to cause a problem (low, medium or high), judged from how the "
        "thing is tagged, how old it is and how much it is used.",
    ),
    _term("Owner", "the person who will make the change."),
    _term(
        "Mark as done",
        "tells Cloudoptics you made the change. Cloudoptics then checks your account within "
        "about three days to confirm it.",
        r"\bmark(?:ed)? (?:it )?(?:as )?done\b",
    ),
    _term(
        "Not relevant",
        "tells Cloudoptics this one doesn't apply to you. It leaves your list, and "
        "recommendations of other kinds come first in your next reviews.",
    ),
    _term(
        "Console",
        "your cloud provider's website, where you manage your account.",
        r"\b(?:console|portal)\b",
    ),
    _term(
        "Command",
        "a line you paste into a terminal, or into AWS CloudShell in the AWS console, to make "
        "the change.",
        r"\bcommands?\b",
    ),
    _term(
        "Server",
        "a computer you rent from your cloud provider by the hour. AWS calls it an instance, "
        "Azure and Google Cloud a VM (virtual machine), DigitalOcean a Droplet. To terminate "
        "one is to delete it for good.",
        r"\b(?:[Ss]ervers?|[Ii]nstances?|VMs?|Droplets?|[Tt]erminate)\b",
        exact=True,
    ),
    _term(
        "Server type",
        "AWS's name for a server's size, such as t3.micro: the family (t3), then the size "
        "(micro). A bigger size has more processors and memory and costs more an hour.",
        r"\b[a-z][a-z0-9-]*\d[a-z0-9-]*\.(?:nano|micro|small|medium|large|\d*xlarge|metal)\b",
        exact=True,
    ),
    _term(
        "Image (AMI)",
        "a saved copy of a whole server, from which a new server can be started.",
        r"\b(?:AMI|[Ii]mages?)\b",
        exact=True,
    ),
    _term(
        "EC2",
        "AWS's service for servers and their disks. The EC2 console is where you manage them.",
        exact=True,
    ),
    _term(
        "Volume",
        "a disk for a server. It is charged for its size every month, even when no server uses "
        "it (unattached).",
        r"\b(?:volumes?|disks?|unattached)\b",
    ),
    _term(
        "Snapshot",
        "a saved copy of a disk, kept as a backup. It is charged for its size every month "
        "while you keep it.",
        r"\bsnapshots?\b",
    ),
    _term(
        "SSD",
        "a fast kind of disk storage. General Purpose SSD (gp2, gp3) is AWS's usual disk.",
        exact=True,
    ),
    _term(
        "IP address",
        "a fixed internet address your provider keeps for you (an Elastic IP, a public, static "
        "or reserved IP). It is charged by the hour even when nothing uses it.",
        r"\b(?:Elastic IPs?|IPs?)\b",
        exact=True,
    ),
    _term(
        "DNS",
        "the internet's address book: it turns a name such as app.example.com into the "
        "address of the server or load balancer behind it.",
        exact=True,
    ),
    _term(
        "Load balancer",
        "a service that shares visitors out between your servers (its targets). It is charged "
        "by the hour even when no server is behind it.",
        r"\b(?:load balancers?|targets?)\b",
    ),
    _term(
        "gp2 and gp3",
        "two kinds of AWS disk storage. gp3 costs about a fifth less than gp2 and is at least "
        "as fast for most uses.",
        r"\bgp[23]\b",
    ),
    _term(
        "GiB",
        "a measure of storage size, about a billion bytes (GB is about the same; a MiB is about "
        "a million bytes, a KB about a thousand).",
        r"\b(?:[KMGT]i?B)(?:/s)?(?=\W|$)",
        exact=True,
    ),
    _term(
        "CPU",
        "the server's processor. Almost no CPU use means the server is doing almost nothing.",
        exact=True,
    ),
    _term(
        "IOPS",
        "how many reads and writes a disk can do each second. Provisioned IOPS are paid for "
        "whether they are used or not.",
        exact=True,
    ),
    _term(
        "Throughput",
        "how much data a disk can read or write each second. Latency is how long each read or "
        "write takes.",
        r"\b(?:throughput|latency)\b",
    ),
    _term(
        "CloudWatch",
        "AWS's monitoring, in the AWS console: graphs over time of how much each thing is used "
        "and how quickly it answers.",
        exact=True,
    ),
    _term(
        "Graviton",
        "AWS's own processors (Arm). Servers that use them cost less, but your software must "
        "be built for Arm.",
        r"\b(?:Graviton|Arm|arm64)\b",
        exact=True,
    ),
    _term(
        "Extended Support",
        "a charge AWS adds when a database or Kubernetes version is past its normal support. "
        "Upgrading the version stops it.",
    ),
    _term(
        "Kubernetes",
        "software that runs your applications across a group of servers. EKS is AWS's version "
        "of it.",
        r"\b(?:Kubernetes|EKS)\b",
        exact=True,
    ),
    _term(
        "NAT gateway",
        "a service that lets your private servers reach the internet. It is charged by the "
        "hour even when no traffic goes through it.",
    ),
    _term(
        "VPC",
        "your private network in AWS. A VPC endpoint is a private connection from it to an AWS "
        "service, charged by the hour, used or not. Route tables decide where its traffic goes, "
        "subnets divide it into parts and security groups decide what may connect to what.",
        r"\b(?:VPC(?: endpoints?)?|route tables?|subnets?|security groups?|requester-managed)\b",
    ),
    _term(
        "Client VPN",
        "an AWS service that lets people connect their own computers to your VPC from anywhere. "
        "It is charged by the hour for each subnet attached to it, even when no one connects, "
        "and for each connection.",
        r"\bClient VPN(?: endpoints?)?\b",
        exact=True,
    ),
    _term(
        "ID",
        "the name AWS gives each thing it runs for you, such as nat-0abc123.",
        exact=True,
    ),
    _term(
        "S3",
        "AWS's file storage. A bucket holds the files (objects); each storage class (Standard, "
        "Intelligent-Tiering, Infrequent Access) has its own prices for keeping and reading "
        "them. Lifecycle rules move files between storage classes by age; Batch Operations "
        "changes many files at once.",
        r"\b(?:S3|[Bb]uckets?|[Oo]bjects?|[Ss]torage class(?:es)?|Intelligent-Tiering|"
        r"[Ll]ifecycle rules?|Batch Operations)\b",
        exact=True,
    ),
    _term(
        "Savings Plan",
        "a promise to AWS to spend a fixed amount an hour for one year, in return for lower "
        "prices. No Upfront means it is billed monthly. It can't be cancelled after the "
        "return window.",
        r"\bSavings Plans?\b",
    ),
    _term(
        "Database",
        "where your application keeps its data. RDS is AWS's database service and Cloud SQL "
        "is Google Cloud's (a DB instance is one database server).",
        r"\b(?:RDS|(?:Cloud )?SQL|DB)\b",
        exact=True,
    ),
    _term(
        "DynamoDB",
        "an AWS database service that keeps data in tables. Its Standard-IA (Infrequent Access) "
        "table class costs less a month to keep the data and more for each read and write, so "
        "it suits a table whose storage is most of its cost.",
        r"\b(?:DynamoDB(?: Standard-IA)?|Standard-IA)\b",
        exact=True,
    ),
    _term(
        "Deallocate",
        "stop an Azure VM so that Azure no longer charges for it (a stopped VM is still charged).",
    ),
    _term(
        "Non-production",
        "used for testing or development, not by your customers.",
    ),
    _term(
        "Tag",
        "a label (a key and a value) you put on something in your cloud account, so tools can "
        "find it. A stack is a set of AWS resources made together from one template.",
        r"\b(?:[Tt]ags?|[Ss]tack)\b",
        exact=True,
    ),
    _term(
        "Region",
        "the place where your provider runs something, such as eu-west-2 (London).",
        r"\b(?:regions?|[a-z]{2}-[a-z]+-\d)\b",
    ),
)


def used(text: str) -> list[Term]:
    """The terms ``text`` uses, in ``TERMS`` order, with those their meanings use in turn (a
    meaning can name another term), so the list explains itself too."""
    found: list[Term] = []
    seen = text
    while True:
        more = [t for t in TERMS if t not in found and t.pattern.search(seen)]
        if not more:
            return [t for t in TERMS if t in found]
        found += more
        seen = " ".join(t.meaning for t in more)


def explain(term: Term) -> str:
    """ "Forecast: our estimate of ..." """
    return f"{term.name}: {term.meaning}"
