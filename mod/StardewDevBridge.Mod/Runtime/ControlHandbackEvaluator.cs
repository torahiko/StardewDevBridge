namespace StardewDevBridge.Mod.Runtime;

public sealed record ControlReadinessInput(
    int LoadGeneration,
    bool IsWorldReady,
    bool WorldInvalidated,
    bool IsActiveWindow,
    bool HasKeyboardFocus,
    bool IsSinglePlayer,
    int GameTicks,
    string? ActiveMenuType,
    bool HasChildMenu,
    int NextMenuCount,
    string? OverlayMenuType,
    bool ChatActive,
    bool KeyboardSubscriberActive,
    bool TextEntryActive,
    bool EmoteMenuActive,
    bool EventUp,
    string? CurrentMinigameType,
    bool Paused,
    bool FreezeControls,
    bool GlobalFade,
    bool FadeToBlack,
    bool IsWarping,
    bool UsingTool,
    bool CanMove,
    bool IsPlayerFree);

public sealed record ControlEvaluationResult(
    bool PlayerControlReady,
    IReadOnlyList<string> Blockers);

public static class ControlHandbackEvaluator
{
    public static ControlEvaluationResult Evaluate(ControlReadinessInput input)
    {
        var blockers = new List<string>();

        if (!input.IsWorldReady) blockers.Add("not_in_world");
        if (input.WorldInvalidated) blockers.Add("world_invalidated");
        if (!input.IsActiveWindow) blockers.Add("not_active_window");
        if (!input.HasKeyboardFocus) blockers.Add("no_keyboard_focus");
        if (!input.IsSinglePlayer) blockers.Add("not_single_player");
        if (!string.IsNullOrEmpty(input.ActiveMenuType)) blockers.Add($"active_menu:{input.ActiveMenuType}");
        if (input.HasChildMenu) blockers.Add("child_menu");
        if (input.NextMenuCount > 0) blockers.Add("next_menu_pending");
        if (!string.IsNullOrEmpty(input.OverlayMenuType)) blockers.Add("overlay_menu");
        if (input.ChatActive) blockers.Add("chat_active");
        if (input.KeyboardSubscriberActive) blockers.Add("keyboard_subscriber");
        if (input.TextEntryActive) blockers.Add("text_entry");
        if (input.EmoteMenuActive) blockers.Add("emote_menu");
        if (input.EventUp) blockers.Add("event_up");
        if (!string.IsNullOrEmpty(input.CurrentMinigameType)) blockers.Add("minigame");
        if (input.Paused) blockers.Add("paused");
        if (input.FreezeControls) blockers.Add("freeze_controls");
        if (input.GlobalFade) blockers.Add("global_fade");
        if (input.FadeToBlack) blockers.Add("fade_to_black");
        if (input.IsWarping) blockers.Add("warping");
        if (input.UsingTool) blockers.Add("using_tool");
        if (!input.CanMove) blockers.Add("cannot_move");
        if (!input.IsPlayerFree) blockers.Add("player_not_free");

        return new ControlEvaluationResult(blockers.Count == 0, blockers);
    }
}

/// <summary>
/// Counts consecutive valid foreground ticks where Game1.ticks strictly advances and no blockers exist.
/// </summary>
public sealed class StableConditionTracker
{
    private readonly int _expectedLoadGeneration;
    private readonly int _requiredStableTicks;
    private int _consecutive;
    private int? _lastValidGameTicks;

    public StableConditionTracker(int expectedLoadGeneration, int requiredStableTicks = 3)
    {
        if (requiredStableTicks <= 0)
            throw new ArgumentOutOfRangeException(nameof(requiredStableTicks));
        _expectedLoadGeneration = expectedLoadGeneration;
        _requiredStableTicks = requiredStableTicks;
    }

    public int ConsecutiveTicks => _consecutive;
    public int RequiredStableTicks => _requiredStableTicks;

    public bool Update(ControlReadinessInput input, out ControlEvaluationResult eval)
    {
        eval = ControlHandbackEvaluator.Evaluate(input);

        // Wrong generation, unfocused, paused, or any blocker resets streak immediately.
        if (input.LoadGeneration != _expectedLoadGeneration
            || !input.IsActiveWindow
            || input.Paused
            || !eval.PlayerControlReady)
        {
            _consecutive = 0;
            _lastValidGameTicks = null;
            return false;
        }

        // Duplicate GameTicks (stalled frame / same update read twice) does NOT increment.
        if (_lastValidGameTicks.HasValue && input.GameTicks <= _lastValidGameTicks.Value)
            return _consecutive >= _requiredStableTicks;

        _lastValidGameTicks = input.GameTicks;
        _consecutive++;
        return _consecutive >= _requiredStableTicks;
    }
}
