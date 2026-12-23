# Limited admins

## Intent
The owner wants to hand lead answering to other people without giving them the
whole panel, and without their answers teaching the model unless he approves.

Goals
- The owner adds, edits and removes admins from the panel.
- A leads admin gets each lead with the model's suggestion, and can approve it
  or send an answer of their own. No owner approval is needed to send.
- The owner sees every answer an admin sends, and a log of them in the panel.
- An admin's own text is stored for the model only after the owner approves.

Non-goals: roles hierarchy, assigning leads to a particular admin, a web panel.
Anti-goals: an admin reaching accounts, settings, backups or admin management;
an unapproved answer shaping replies to other customers; two answers to one lead.

## Approaches
1. **Limited admins in the database, one card per person (picked).** Everything
   is managed from the panel and permissions are checked per button.
2. More ids in ADMIN_IDS: smallest change, but gives full access and needs the server.
3. Use the management group: already lets a team answer, but no per-person
   permissions, no follow-up and no learning approval.

## Behaviour
- Owner = first id in ADMIN_IDS. Other ADMIN_IDS keep full panel access as today.
  Only the owner manages limited admins and approves learning.
- Adding: one-time invite link, valid 24 hours. Opening it registers that
  account, tells the owner, and shows the admin their menu. Strangers and
  used/expired links get no answer.
- Permissions: leads (default on), all private messages, stats, ad texts,
  groups and join queue, start/stop posting. Checked on every message and
  button, so removal or a change takes effect immediately.
- Never available to limited admins: accounts, settings, backups, saved
  answers, admin management.
- Lead cards go to the owner and every admin with the leads permission. First
  answer wins; the other cards then name who answered.
- Admin card: answer in group, answer in private, own answer. Rejecting a
  suggestion stays with the owner because it steers the model.
- Follow-up private messages of a lead go to the owner and to the admin who
  answered it. Other private messages need the private messages permission.
- Own answer: typed as a reply to the prompt and sent at once. The existing
  safety checks (length, links in groups, account limits) still apply.
- Every admin answer shows up on the owner's own lead card: the card is edited in
  place to say who answered, what was sent, where, and whether delivery worked.
  When the text is the admin's own, the card asks whether the model should keep
  it: learn tone / store exact text (only when reusable) / do not store.
  A reply to a forwarded private message that has no card is sent to the owner
  as a reply under that forwarded message, with the same buttons.
- Every answer is also announced in the management group with the admin's name, in
  a topic the bot makes on first use. Without topics or the right to manage them
  it goes to the group itself. The owner can decide about learning there too.
- Answers team members give under a lead report in that group are recorded and
  counted the same way, and the report itself shows who answered.
- Until approved, the text is used only as history in the same customer's
  conversation, so the model does not contradict it.
- The panel has a paged log of all admin answers, filterable by admin.
- Results per admin: customers answered, buyers, conversion rate, and the list of
  buyers, for 7 days / 30 days / all time. Buyers come from the confirmed
  purchases Herald already syncs. A purchase counts for one admin only: the last
  one who answered that customer in the 7 days before the payment.
- If the model fails to draft for a lead, admins still get the lead, with only
  the own-answer button.

## Left to the builder
Table layout, wording, page sizes, handling of blocked bots.
