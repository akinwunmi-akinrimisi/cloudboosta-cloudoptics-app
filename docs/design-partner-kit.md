# Cloudoptics design-partner kit

> **Draft for founder review before use.** Written 25 Dec 2026 for PRD v2 stage 3c. Do not send it to
> anyone until the founder has approved it and the open points at the end are settled. The six
> questions below are the approved wording (product angles review, 15 Dec 2026, decision 4); the
> app shows the same text to staff and a test keeps the two the same
> (`apps/api/tests/test_partner_measures.py`).

## Who this is for

Startups that pay an AWS bill and want to see what it really costs them, in US dollars and in naira
or pounds. We are looking for 8 to 12 of them for the beta, starting in Nigeria.

## What you get

- **Cloudoptics free during the beta.** _Founder: say here what partners are asked for during the
  beta (for example whether a card is ever asked for), and what notice they get before paid plans
  start. Nothing about cards is promised until you write it._
- **A discount when paid plans start.** _Founder: set the amount and how long it lasts before this
  kit is used (PRD v2 pricing rules, "design partners free during beta plus a launch discount";
  prices are set in stage 4a)._
- **What the product does today, on your own account.** Within minutes of connecting: your AWS
  accounts and the first recommendations, once the first resource scan has run. Within a day: your
  costs in US dollars, and in naira (NGN) or pounds (GBP) if you choose, when AWS delivers the first
  bill export. In the following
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

**How we time the 15 minutes.** From when the first person on your team signed up to Cloudoptics to
the first time the AWS access check passed. If our staff set up your workspace for you, the clock
starts when you sign up, not when we made it. Both times are records the app already keeps (your
sign-up and the access check's result); nothing extra is tracked.

## The six questions

1. What rate did your bank or card charge on last month's cloud bill, and do you know it?
2. Are you on startup credits? When do they end, and what will the first real bill be?
3. Has a cloud charge ever been declined, or hit a card limit?
4. Would you give a second read-only role that sees settings (not data) for a cost-per-application map?
5. Does the CBN rule on payment data, or Kenya's transfer guidance, affect where you host?
6. What would you pay a month, in naira, and how would you prefer to pay?

A member of the Cloudoptics team writes your answers down against your workspace, with which of our
staff recorded each one (their Cloudoptics account, shown as their email) and the date. Only
Cloudoptics staff can see them. Please leave out other people's personal details. Your answers are
deleted when you leave the programme. If you delete your workspace, they go with it at the end of
the workspace-deletion grace period (7 days today), and our database backups keep them until those
backups expire (7 days later).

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
  workspace. The times come from your sign-up, the AWS access check's result and the app's
  first-time records (when your first costs and recommendations arrived). The actions your team
  took, such as acting on a recommendation, creating a budget, changing alert settings, making an
  export or sending a report, come from your workspace's audit log, which your admins can read in
  Settings; anything our staff did in your workspace is left out. There are no third-party
  trackers and no extra tracking in the app. Each time a member of our staff opens the list of
  design partners or your partner record, your audit log records it.

**Leaving.** Tell us and we take you out of the programme and delete your answers. To remove
Cloudoptics' access to AWS, delete the stack: see
[Removing access](/how-it-works#removing-access). Deleting your workspace deletes its data, as the
[privacy notice](/privacy#retention) describes.

## Open points for the founder (remove this section before use)

- **The launch discount:** amount and length (above).
- **During the beta:** what partners are asked for (cards included) and the notice before paid
  plans (the placeholder above).
- **What counts as an active partner** for the exit gate's "at least 8 active partners": the app
  shows each partner's last recorded action; the definition is yours.
- **The privacy notice** is still a draft (legal pages go live at the stage 3a exit gate) and has no
  row yet for design-partner answers or for which staff member recorded them and when. Add one (what,
  why, the legal basis, how long) before the kit is used. It must also name the new purpose of the
  audit log and the sign-up and connection records: product analytics on the beta (above). ADR-034
  lists what the privacy work (PR #200, ADR-027) needs to cover.
- **How partners reach us:** the support channel is still open (docs/14 §11 Q10). Add it here.
- **Links** are to the public site (`/how-it-works`, `/security`, `/privacy`); use full addresses if
  the kit is sent as a file.
