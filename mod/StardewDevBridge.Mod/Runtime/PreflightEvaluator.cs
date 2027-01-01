namespace StardewDevBridge.Mod.Runtime;

public sealed record PreflightCheckInput(
    bool RequireLease,
    bool LeaseAuthorized,
    bool IsActiveWindow,
    bool HasKeyboardFocus,
    bool IsSinglePlayer,
    bool IsWorldReady,
    bool WorldInvalidated,
    bool HasActiveOp,
    string? ExpectedMenuType,
    string? ActualMenuType,
    string? ExpectedLayoutId,
    string? ActualLayoutId,
    bool TargetAlreadyDown,
    bool TargetSuppressed,
    bool ModifierConflict,
    bool UserTakeoverDetected,
    bool ChatActive,
    bool TextEntryActive,
    string? OverlayMenuType = null,
    bool KeyboardSubscriberActive = false,
    bool EmoteMenuActive = false,
    IReadOnlyList<string>? ExpectedMenuChain = null,
    IReadOnlyList<string>? ActualMenuChain = null,
    int? ExpectedActiveTab = null,
    int? ActualActiveTab = null);

public sealed record PreflightCheckResult(
    bool Allowed,
    string? PrimaryErrorCode,
    IReadOnlyList<string> Reasons);

public static class PreflightEvaluator
{
    public static PreflightCheckResult Evaluate(PreflightCheckInput input)
    {
        var reasons = new List<string>();
        string? primary = null;

        void Fail(string code, string reason)
        {
            primary ??= code;
            reasons.Add(reason);
        }

        if (input.RequireLease && !input.LeaseAuthorized)
            Fail("lease_required", "lease_not_authorized");
        if (!input.IsWorldReady || input.WorldInvalidated)
            Fail("preflight_failed", "world_not_ready");
        if (!input.IsSinglePlayer)
            Fail("preflight_failed", "not_single_player");
        if (!input.IsActiveWindow)
            Fail("preflight_failed", "not_active_window");
        if (!input.HasKeyboardFocus)
            Fail("preflight_failed", "no_keyboard_focus");
        if (input.HasActiveOp)
            Fail("busy", "active_op_in_progress");
        if (input.UserTakeoverDetected)
            Fail("preflight_failed", "user_takeover");
        if (input.ChatActive)
            Fail("preflight_failed", "chat_active");
        if (input.TextEntryActive)
            Fail("preflight_failed", "text_entry_active");
        if (input.OverlayMenuType != null)
            Fail("preflight_failed", $"overlay_menu:{input.OverlayMenuType}");
        if (input.KeyboardSubscriberActive)
            Fail("preflight_failed", "keyboard_subscriber_active");
        if (input.EmoteMenuActive)
            Fail("preflight_failed", "emote_menu_active");
        if (input.TargetAlreadyDown)
            Fail("preflight_failed", "target_already_down");
        if (input.TargetSuppressed)
            Fail("preflight_failed", "target_suppressed");
        if (input.ModifierConflict)
            Fail("preflight_failed", "modifier_conflict");

        if (input.ExpectedMenuType != null && !string.Equals(input.ExpectedMenuType, input.ActualMenuType, StringComparison.Ordinal))
            Fail("stale_target", "menu_type_mismatch");
        if (input.ExpectedLayoutId != null && !string.Equals(input.ExpectedLayoutId, input.ActualLayoutId, StringComparison.Ordinal))
            Fail("stale_target", "layout_id_mismatch");
        if (input.ExpectedMenuChain != null && !MenuChainEquals(input.ExpectedMenuChain, input.ActualMenuChain))
            Fail("stale_target", "menu_chain_mismatch");
        if (input.ExpectedActiveTab.HasValue && input.ActualActiveTab != input.ExpectedActiveTab.Value)
            Fail("stale_target", "active_tab_mismatch");

        return new PreflightCheckResult(reasons.Count == 0, primary, reasons);
    }

    private static bool MenuChainEquals(IReadOnlyList<string> expected, IReadOnlyList<string>? actual)
    {
        if (actual == null || expected.Count != actual.Count)
            return false;
        for (int i = 0; i < expected.Count; i++)
        {
            if (!string.Equals(expected[i], actual[i], StringComparison.Ordinal))
                return false;
        }
        return true;
    }
}
