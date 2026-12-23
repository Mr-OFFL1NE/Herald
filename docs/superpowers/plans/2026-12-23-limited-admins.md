# Limited Admins Implementation Plan

**Goal:** Let the owner add limited admins who answer leads, with owner-approved learning and per-admin sales results.

**Architecture:** `herald.py` keeps its single-file layout (the deploy script ships a fixed file list). `Store` holds admins, invites, per-admin cards and answers; `Control` gates every message and button; `Panel` gets owner-only screens and a filtered panel for admins.

**Spec:** docs/superpowers/specs/2026-12-23-limited-admins-design.md

## Global Constraints
- Database changes only add tables and columns, so the previous release still runs.
- No new dependency. Python 3.11 and 3.12. Existing 170 tests stay green.
- Owner = `cfg.control_chat_id`.

## Review Focus
- Two people answer one lead at once: exactly one delivery.
- An admin is removed or loses a permission while a prompt is open: nothing is sent.
- A limited admin replays a button or reply id from someone else's chat: refused.
- An admin has blocked the bot: the owner and other admins still get the lead.
- Delivery fails or is uncertain: owner sees that, and no learning buttons appear.

## Tasks (tests in test_herald_admins.py)
- [x] 1. Store: `panel_admins`, `panel_admin_invites`, `ai_review_cards`, `admin_answers`; `redeem_admin_invite`, `decide_admin_answer`, `admin_performance`, `admin_sales`.
- [x] 2. Access: invite redemption, `limited_perms`, message/button gate, filtered panel.
- [x] 3. Leads: a card per admin, approve / own answer, owner's card edited, learning decision.
- [x] 4. Private messages: follow-ups to the answering admin, reply bridge.
- [x] 5. Owner screens: admins, permissions, answer log, results and buyers; help topic.
