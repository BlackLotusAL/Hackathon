package bot;

import bot.sdk.BoardTypes.Beam;
import bot.sdk.BoardTypes.BoostZone;
import bot.sdk.BoardTypes.CoreState;
import bot.sdk.BoardTypes.FinalsInit;
import bot.sdk.BoardTypes.FinalsParams;
import bot.sdk.BoardTypes.FinalsTurn;
import bot.sdk.BoardTypes.Point;
import bot.sdk.GameMap;
import bot.sdk.InitState;
import bot.sdk.TurnState;
import com.fasterxml.jackson.databind.JsonNode;
import java.util.ArrayList;
import java.util.List;
import java.util.Set;
import java.util.function.Function;

final class StateDecoder {
    private StateDecoder() {}

    static final class InvalidState extends RuntimeException {}

    static InitState init(JsonNode msg) {
        int seat = integer(msg.path("seat"));
        int maxTurns = integer(msg.path("max_turns"));
        if (seat < 0 || seat > 1 || maxTurns < 1) {
            throw new InvalidState();
        }
        return new InitState(seat, maxTurns, map(msg.path("map")), finalsInit(msg.path("finals")));
    }

    private static GameMap map(JsonNode value) {
        String stage = text(value.path("stage"));
        int size = integer(value.path("size"));
        if (!"prelim".equals(stage) || size != 41) {
            throw new InvalidState();
        }
        return new GameMap(text(value.path("id")), stage, size,
                list(value.path("terrain"), StateDecoder::text),
                pair(value.path("calib"), StateDecoder::coordinates),
                list(value.path("boost_zones"), StateDecoder::boostZone));
    }

    static TurnState turn(JsonNode msg) {
        return new TurnState(integer(msg.path("turn")),
                list(msg.path("owner"), StateDecoder::text), list(msg.path("contour"), StateDecoder::text),
                pair(msg.path("beams"), StateDecoder::beam), pair(msg.path("score"), StateDecoder::integer),
                pair(msg.path("lead_turns"), StateDecoder::integer), pair(msg.path("time_us"), StateDecoder::integer),
                finalsTurn(msg.path("finals")));
    }

    private static FinalsInit finalsInit(JsonNode value) {
        if (value.isMissingNode() || value.isNull()) {
            return null;
        }
        JsonNode params = value.path("params");
        if (!params.isObject()) {
            throw new InvalidState();
        }
        JsonNode rate = params.path("core_closure_bonus_rate");
        if (!rate.isNumber()) {
            throw new InvalidState();
        }
        return new FinalsInit(new FinalsParams(
                integer(params.path("restart_turns")),
                integer(params.path("core_first_spawn")),
                integer(params.path("core_hold_turns")),
                integer(params.path("core_cooldown")),
                integer(params.path("core_forecast")),
                rate.asDouble(),
                integer(params.path("bounty_per_cell")),
                integer(params.path("bounty_base_cap")),
                integer(params.path("bounty_comeback_mult"))));
    }

    private static FinalsTurn finalsTurn(JsonNode value) {
        if (value.isMissingNode() || value.isNull()) {
            return null;
        }
        JsonNode core = value.path("core");
        if (!core.isObject()) {
            throw new InvalidState();
        }
        JsonNode posNode = core.path("pos");
        Point pos = (posNode.isMissingNode() || posNode.isNull()) ? null : coordinates(posNode);
        return new FinalsTurn(
                pair(value.path("bonus_score"), StateDecoder::integer),
                new CoreState(text(core.path("state")), integer(core.path("zone_idx")), pos,
                        integer(core.path("holder")), integer(core.path("hold_left")),
                        integer(core.path("respawn_in"))),
                list(value.path("events"), JsonNode::toString));
    }

    static int integer(JsonNode value) {
        if (!value.isIntegralNumber() || !value.canConvertToInt()) {
            throw new InvalidState();
        }
        return value.intValue();
    }

    private static String text(JsonNode value) {
        if (!value.isTextual()) {
            throw new InvalidState();
        }
        return value.textValue();
    }

    private static Point coordinates(JsonNode value) {
        List<Integer> xy = pair(value, StateDecoder::integer);
        return new Point(xy.get(0), xy.get(1));
    }

    private static BoostZone boostZone(JsonNode value) {
        return new BoostZone(coordinates(value.path("marker")),
                Set.copyOf(list(value.path("cells"), StateDecoder::coordinates)));
    }

    private static Beam beam(JsonNode value) {
        String dir = text(value.path("dir"));
        JsonNode alive = value.path("alive");
        if (dir.length() != 1 || "UDLR".indexOf(dir.charAt(0)) < 0 || !alive.isBoolean()) {
            throw new InvalidState();
        }
        return new Beam(integer(value.path("seat")), integer(value.path("x")), integer(value.path("y")),
                dir.charAt(0), integer(value.path("speed")), alive.booleanValue(),
                integer(value.path("restart_in")));
    }

    private static <T> List<T> list(JsonNode value, Function<JsonNode, T> decode) {
        if (!value.isArray()) {
            throw new InvalidState();
        }
        List<T> result = new ArrayList<>(value.size());
        for (JsonNode item : value) {
            result.add(decode.apply(item));
        }
        return result;
    }

    private static <T> List<T> pair(JsonNode value, Function<JsonNode, T> decode) {
        if (!value.isArray() || value.size() != 2) {
            throw new InvalidState();
        }
        return List.of(decode.apply(value.get(0)), decode.apply(value.get(1)));
    }
}
