# Cloudoptics design-partner kit

> **Draft for founder review before use.** Written 25 Dec 2026 for PRD v2 stage 3c. Do not send it to
> anyone until the founder has approved it and the open points at the end are settled. The six
> questions below are the approved wording (product angles review, 15 Dec 2026, decision 4); the
> app shows the same text to staff and a test keeps the two the same
> (`apps/api/tests/test_partner_measures.py`).

## Who this is for

Startups that pay an AWS bill and want to see what it really costs them, in US dollars and in their
own currency. We are looking for 8 to 12 of them for the beta, starting in Nigeria.

## What you get

- **Cloudoptics free during the beta.** We never ask for a card during the beta, so there is nothing
  on file to charge. If we introduce paid plans, we will tell you what they cost and give you notice
  before anything is charged.
- **A discount when paid plans start.** _Founder: set the amount and how long it lasts before this
  kit is used (PRD v2 pricing rules, "design partners free during beta plus a launch discount";
  prices are set in stage 4a)._
- **What the product does today, on your own account.** Within minutes of connecting: your AWS
  accounts and the first recommendations, once the first resource scan has run. Within a day: your
  costs in US dollars and your currency, when AWS delivers the first bill export. In the following
  weeks: verified savings, as your changes show up in the bills. The full list is on
  [How it works](/how-it-works#afterwards).
- **A say in what we build next.** We read the beta's feedback every week.

## What we ask of you

- **Connect one AWS account** (below). Access is read-only.
- **Use Cloudoptics in your normal week**, and tell us what helps and what gets in the way.
- **Answer the six questions** below, in a short conversation with us. You can skip any of them.

## Connect AWS in under 15 minutes

The steps are on [How it works](/how-it-works), with a checklist under
[Before you start](/how-it-works#before-you-start). In short:

1. Sign up and create your workspace: a name and a country, under a minute.
2. **Connect AWS:** one CloudFormation stack in the AWS account that receives the bill (with AWS
   Organizations, the management account). The steps in AWS take about 3 minutes.
3. **Check access:** Cloudoptics checks every permission it needs and tells you which, if any, is
   missing.

**Not the person with AWS access?** In the connect step, use "Not you? Send this to your admin". Your
cloud admin gets a link that opens only the connect step. They finish it without joining your
workspace and without seeing any costs, and you see when they have connected.

The roles Cloudoptics uses read only; the actions they can and cannot take are listed on
[How it works](/how-it-works#permissions) and, one by one, on the
[security page](/security#permissions). What it costs you in AWS is under
[AWS charges](/how-it-works#aws-costs).

**How we time the 15 minutes.** From when your workspace was created to the first time the AWS
access check passed. Both times are records the app already keeps; nothing extra is tracked.

## The six questions

1. What rate did your bank or card charge on last month's cloud bill, and do you know it?
2. Are you on startup credits? When do they end, and what will the first real bill be?
3. Has a cloud charge ever been declined, or hit a card limit?
4. Would you give a second read-only role that sees settings (not data) for a cost-per-application map?
5. Does the CBN rule on payment data, or Kenya's transfer guidance, affect where you host?
6. What would you pay a month, in naira, and how would you prefer to pay?

A member of the Cloudoptics team writes your answers down against your workspace, with their name and
the date. Only Cloudoptics staff can see them. Please leave out other people's personal details.
Your answers are deleted if you leave the programme or delete your workspace.

## What Cloudoptics reads and keeps

- **From your AWS account:** your bills (the bill export the stack sets up, and Cost Explorer) and a
  list of your resources and their settings, through read-only roles. Cloudoptics never changes
  anything in your account, and never reads what is in your databases, your secrets, or files
  outside the bill-export bucket the stack creates. Details:
  [What Cloudoptics reads from your cloud accounts](/privacy#cloud).
- **About you and your team:** what the privacy notice lists under
  [What we use, why, and on what basis](/privacy#what), kept for as long as
  [How long we keep it](/privacy#retention) says.
- **For the beta:** to see how the beta is going, we use records the app already keeps for your
  workspace: when it was created, when AWS first connected, when your first costs and
  recommendations arrived, and actions your team took, such as acting on a recommendation, creating a
  budget, changing alert settings, making an export or sending a report. These come from your
  workspace's audit log, which your admins can read in Settings. There are no third-party trackers
  and no extra tracking in the app. When a member of our staff opens your partner record, your audit
  log records it.

**Leaving.** Tell us and we take you out of the programme and delete your answers. To remove
Cloudoptics' access to AWS, delete the stack: see
[Removing access](/how-it-works#removing-access). Deleting your workspace deletes its data, as the
[privacy notice](/privacy#retention) describes.

## Open points for the founder (remove this section before use)

- **The launch discount:** amount and length (above).
- **The privacy notice** is still a draft (legal pages go live at the stage 3a exit gate) and has no
  row yet for design-partner answers or for the staff name and date kept with them. Add one (what,
  why, the legal basis, how long) before the kit is used; ADR-034 lists what the privacy work
  (PR #200, ADR-027) needs to cover.
- **How partners reach us:** the support channel is still open (docs/14 §11 Q10). Add it here.
- **Links** are to the public site (`/how-it-works`, `/security`, `/privacy`); use full addresses if
  the kit is sent as a file.
