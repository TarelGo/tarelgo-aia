# SKILL catalog — TarelGo AIA / task-composer v3

> tarelgo:composer:v3 · 47 skills in kebab-case, SKILL.md format.
> A skill is a prompt contract: a name, a description and wiring to REAL
> kernel and plugin actions. The composer (`compose_skills`, `compose_guide`
> with `params.skill`) hands the catalog to the LLM; the meta skill
> plan-task-with-template-composer turns a task in words into a Trail.

| Category | Skills | Examples |
| --- | --- | --- |
| Top-10 must-haves (do these first) | 10 | post-to-discourse, send-telegram-notification, send-discord-message... |
| Content and publishing | 7 | publish-to-telegram-channel, publish-to-x, publish-to-reddit... |
| Forums and audiences | 5 | moderate-discourse-thread, answer-forum-question, summarize-thread... |
| Monitoring and listening | 5 | monitor-brand-mentions, track-competitor-prices, review-monitor... |
| Lead generation and sales | 5 | find-hot-leads, draft-outreach-message, route-lead-to-crm... |
| Reports and analytics | 4 | daily-digest, weekly-kpi-report, cost-watchdog... |
| Development and DevOps | 5 | code-review-pr, write-tests, check-ci-status... |
| Payments and Solana | 5 | create-solana-invoice, watch-incoming-payment, request-signature... |
| Meta skills (for the pride itself) | 1 | plan-task-with-template-composer |

## Top-10 must-haves (do these first)

- **post-to-discourse** — Create a Discourse topic or reply — the base skill for anyone with a forum.
- **send-telegram-notification** — Send a Telegram notification with HITL buttons — the pride's base control channel.
- **send-discord-message** — Messages and approvals in a Discord channel — the same, for teams on Discord.
- **fetch-rss-digest** — Collect new RSS items and build a digest — the core of the Patrol.
- **watch-page-changes** — Track changes on a page (price, terms, announcement) and notify.
- **draft-and-approve-post** — Draft a post and send it for confirmation before publishing.
- **triage-inbox** — Read the inbox (email/forum/chat), sort out what matters and propose replies.
- **daily-report** — Collect the day's metrics and events and send a report to Telegram/email.
- **web-research-summary** — Find sources on a topic, summarize them and return a brief with links.
- **lead-capture-from-comments** — Find people with intent in the comments and build a lead list.

## Content and publishing

- **publish-to-telegram-channel** — A post to a Telegram channel, with Markdown and media.
- **publish-to-x** — A post/thread on X — with the paid-API flag.
- **publish-to-reddit** — A post to a subreddit, with its rules respected.
- **cross-post-content** — One piece of content to several platforms, on a schedule.
- **content-calendar-runner** — Run publications by the calendar.
- **generate-seo-meta** — Title, description and og tags for a post.
- **reply-to-comments** — Draft replies to comments, with HITL.

## Forums and audiences

- **moderate-discourse-thread** — Check a thread for toxicity/spam and propose an action.
- **answer-forum-question** — Draft an answer to a question from the knowledge base.
- **summarize-thread** — A short summary of a long discussion.
- **welcome-new-member** — A greeting for the newcomer, with useful links.
- **escalate-unanswered** — Find unanswered questions and notify the alpha.

## Monitoring and listening

- **monitor-brand-mentions** — Brand mentions across the web and social networks.
- **track-competitor-prices** — Changes in competitors' prices and terms.
- **review-monitor** — Reviews: Yandex Maps, 2GIS, Trustpilot, G2.
- **trend-hunter** — Trends on a topic (Google/Twitter/Telegram).
- **rss-content-curator** — A news digest by keyword.

## Lead generation and sales

- **find-hot-leads** — Hunt for hot requests on forums and in comments.
- **draft-outreach-message** — A personal message to a lead (a draft).
- **route-lead-to-crm** — Push a lead into AmoCRM/Bitrix24/Google Sheets.
- **follow-up-sequence** — A follow-up message sequence (with HITL).
- **collect-feedback** — Collect reviews after a closed deal.

## Reports and analytics

- **daily-digest** — The morning digest of events and tasks.
- **weekly-kpi-report** — A report on the week's metrics.
- **cost-watchdog** — Watch the agents' token and money spend.
- **anomaly-alert** — Notify about strange behavior (a sharp rise in errors).

## Development and DevOps

- **code-review-pr** — Review a PR with comments (via the GitHub API).
- **write-tests** — Propose tests for the changed code.
- **check-ci-status** — Track the CI status and notify.
- **incident-triage** — Take the alert, read the logs, propose a fix.
- **changelog-generator** — Assemble a changelog from commits/PRs.

## Payments and Solana

- **create-solana-invoice** — Issue a Solana Pay link/QR.
- **watch-incoming-payment** — Track an incoming transaction by reference.
- **request-signature** — Request a signature via the local tarelgo-signer.
- **internal-payout** — A transfer between the pride's agents (with HITL).
- **bounty-apply** — Find a bounty (Superteam Earn/GitHub) and prepare an application.

## Meta skills (for the pride itself)

- **plan-task-with-template-composer** — Turn a task in words into a Trail — the composer's meta skill.

## How to add your own skill

1. Create the folder `data/plugins/task-composer/skills/<kebab-name>/`
   (the kernel's fs jail; on a name collision the admin catalog wins over bundled).
2. Put a `SKILL.md` with frontmatter there:

   ```
   ---
   name: my-super-skill
   description: One line — what it does (goes into the catalog).
   category: content
   ---
   ```

3. The body — same as bundled: What it does / When to call / Trail flow / HITL /
   AIA wiring. Reference only existing actions.
4. `compose_skills` picks it up immediately — no restart needed (the catalog
   is re-read on every call).

## The name contract

- kebab-case: `^[a-z0-9][a-z0-9-]{1,48}$` (the catalog validator).
- The name is unique; on a collision with bundled the admin catalog (data) wins.
- The file is always named `SKILL.md`, the folder carries the skill's name.
