package bot.sdk;

import java.util.List;
import java.util.Set;

/** Value types shared by the strategy snapshots. */
public final class BoardTypes {
    private BoardTypes() {}

    public record Point(int x, int y) {}

    public record BoostZone(Point marker, Set<Point> cells) {
        public BoostZone {
            cells = Set.copyOf(cells);
        }
    }

    public record Beam(int seat, int x, int y, char dir, int speed, boolean alive,
                       int restartIn) {}

    public record FinalsParams(int restartTurns, int coreFirstSpawn, int coreHoldTurns,
                               int coreCooldown, int coreForecast, double coreClosureBonusRate,
                               int bountyPerCell, int bountyBaseCap, int bountyComebackMult) {}

    public record FinalsInit(FinalsParams params) {}

    public record CoreState(String state, int zoneIdx, Point pos, int holder, int holdLeft,
                            int respawnIn) {}

    public record FinalsTurn(List<Integer> bonusScore, CoreState core, List<String> eventsJson) {
        public FinalsTurn {
            bonusScore = List.copyOf(bonusScore);
            eventsJson = List.copyOf(eventsJson);
        }
    }
}
