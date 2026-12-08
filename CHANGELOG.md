# Changelog

## 1.0.39

- Verify the returned PowerShell prompt from Orca's native output when the renderer still shows an old Resume echo. Require the recorded Codex process to have exited and the pane to report no running agent.

## 1.0.38

- Pick another saved account if the original destination runs out before the chat relaunches, including while the old Codex process is exiting.
- Reconcile a stale Orca working indicator when the original terminal has already printed the verified quit footer. Wait for a verified shell before sending Resume.

## 1.0.37

- Use the verified running Orca turn when the terminal still shows a quota banner from before the switch. Keep review notices scoped to selected chats.

## 1.0.36

- Finish the account switch after verifying the original Codex shutdown. On Windows, corroborate an exit footer with the original terminal's output and the exact process when Orca's foreground status is stale.
- Select the destination account after the original Codex has exited, then launch the saved chat under that account.

## 1.0.35

- Check the native turn when Orca still reports a depleted chat as working. Show the pending turn boundary when a destination already has allowance.
- Check other saved accounts if a queued handoff loses its destination before the original turn settles.

## 1.0.34

- Recover monitoring after a stalled Orca shutdown when a replacement pane starts a newer turn with the same chat and Goal. Require a verified destination pane before recording a successful switch.
- Wait for a clear Codex prompt before submitting Quit and reconcile delayed exits without repeating the command.
- Continue a pending return from weekly fallback when the current turn finishes and five-hour allowance is available.
- Back off incompatible Desktop ownership checks while Orca continues to use the saved Desktop login for account selection.

## 1.0.33

- Retire old handoffs after verifying that a replacement Orca pane has started newer work in the same chat and workspace.
- Preserve the Goal across a relay restart during destination verification. Check the exact pane and require an empty prompt before sending a status command.
- Keep polling other chats when a pane disappears and avoid repeated outgoing quota checks after shutdown.

## 1.0.32

- Finish a stuck Codex shutdown on Windows after checking the original pane, quit footer, stopped turn, Goal, and exact childless Codex process. Wait for exit before relaunching the chat.
- Verify the destination during startup even before the reopened Codex chat appears in Orca's live chat list.

## 1.0.31

- Reconcile an Orca handoff after Codex has exited and disappeared from live discovery. Verify the same stopped turn, Goal and pane before starting the replacement, without sending Quit again.
- Treat a timeout while checking for terminal exit as a live shell rather than failing chat discovery.

## 1.0.30

- Confirm the native Resume Goal menu after a verified Orca handoff, with a saved action record to prevent pressing Enter twice after a restart. Chats without a Goal still receive one Continue.
- Keep a prior account's quota banner from being mistaken for a verified failure of a newly resumed turn.

## 1.0.29

- Use Orca account priorities as preferences and discover newly saved accounts automatically. Prefer usable five-hour accounts over weekly fallback and keep weekly work running when no five-hour account is ready.

## 1.0.28

- Clear an obsolete Orca interrupt when newer work in the same chat, workspace and Goal proves it superseded the interrupt, including after Orca recreates the terminal.
- Skip routine live Codex Desktop checks when Desktop monitoring is disabled with no selected chats or pending recovery.

## 1.0.27

- Keep headless version probes from crashing when a windowed Windows process inherits an invalid stdout handle.
- Report unattached legacy handoffs as needing recovery review instead of falsely waiting for a quota reset when no source pane is available.

## 1.0.26

- Return Orca chats from weekly-only accounts to a usable five-hour account as soon as one is available, using the configured account order and preserving manual pauses.

## 1.0.25

- Reconcile fast Orca Goal resumes from the verified host account and destination login even when shared transcript discovery still points to the old profile.
- Confirm fresh turns and preserve same-Goal completion when the Goal finishes before status refresh; never send a second continuation.

## 1.0.24

- Keep Orca chat selection clickable when upgrading from the older Automatic panel.
- Switch at confirmed exhaustion or a native quota failure. Honor the configured account order and keep checking when both accounts are depleted.
- Read Goals from Orca's configured SQLite location, record the relay's pause before letting the current turn settle, and continue the same chat and Goal after verifying the destination.
- Recover from confirmed partial handoffs and verify new turns without replaying an uncertain continuation.

## 1.0.23

- Add an optional Continue mode for stopped selected Codex chats, including chats without a Goal and blocked work that can continue without human input.
- Persist each continuation before sending, confirm its native message identity, and wait three minutes between retries.
- Recheck the live selection and Continue switch before submission, and share the cooldown with confirmed quota recoveries across restarts.
- Retire old Orca interrupt failures after verifying newer work in the same pane; retain limit banners after resolving managed account bindings.
- Recognize an exact stopped Orca turn with a fresh idle terminal even if its agent hook still reports working.
- Preserve running turns, manual stops, approval requests and all model/permission settings; automatic messages cannot grant human approval.

## 1.0.22

- Resolve a removed Codex Store installation again after an update instead of retaining its obsolete path.
- Retire an old confirmed pause when newer native work has already resumed or failed, and recover confirmed relay pauses without requiring a Goal.
- Retry transient owner-discovery reads at lower concurrency so large saved histories can complete verification before account recovery.
- Refresh delayed native snapshots and retain authorization for chats preserved during a handoff.
- Reopen enabled selected chats after Codex or Windows restarts, with persistent navigation retries and no automatic prompt for a missing owner.
- Retry another account after an exact-message continuation is natively confirmed to have failed on usage or login; retain unconfirmed-send protection.

## 1.0.21

- Recognize verified Git main/worktree root aliases under full access after Codex reopens, while preserving the raw settings and restricted permission checks.
- Retry original-thread reopening after a pre-submission startup failure, and reconcile later verified native turns without replaying an old continuation.
- Prioritize selected and recently active conversations for monitoring; app-wide recovery still verifies the full inventory before a restart.

## 1.0.20

- Preserve a running turn when its saved Goal still says usage limited and fresh allowance is healthy. Continue monitoring the quota threshold and recover when the turn stops for usage or login failure.

## 1.0.19

- Refresh saved-account allowances and failed sign-ins every minute, with the actual interval shown in the panel.
- Schedule checks independently so a slow sign-in does not hold an entire refresh batch, and keep scheduling during long recovery operations.
- Recover selected chats after all accounts are exhausted, including reusing the original account after a verified reset.
- Persist verified screen-only quota failures across monitor restarts so a reset does not erase recovery eligibility.
- Record allowance windows and accepted continuations to prevent repeated sends against stale usage readings.
- Preserve supported Orca sandbox restrictions explicitly and verify resumed turn settings.
- Resume Goals without a token budget while preserving their unlimited budget and accounting.
- List saved Orca chats and keep selected detached conversations visible.
- Add a standalone Windows distribution, installer, automated checks, and MIT license.
