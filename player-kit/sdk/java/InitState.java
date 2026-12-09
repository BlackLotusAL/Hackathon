package bot.sdk;

import bot.sdk.BoardTypes.FinalsInit;

/** The match settings and static map supplied when the match opens. */
public record InitState(int seat, int maxTurns, GameMap map, FinalsInit finals) {
    public InitState(int seat, int maxTurns, GameMap map) {
        this(seat, maxTurns, map, null);
    }
}
