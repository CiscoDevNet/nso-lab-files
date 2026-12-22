package lab.telemetry;

import com.fasterxml.jackson.core.JsonFactory;
import com.fasterxml.jackson.core.StreamReadFeature;
import com.fasterxml.jackson.databind.DeserializationFeature;
import com.fasterxml.jackson.databind.JsonNode;
import com.fasterxml.jackson.databind.ObjectMapper;
import java.math.BigDecimal;
import java.util.Set;

/** Only the pinned NED's reconstructed Chassis temperature snapshot is accepted. */
public final class TemperatureSample {
    private static final ObjectMapper JSON = new ObjectMapper(JsonFactory.builder()
        .enable(StreamReadFeature.STRICT_DUPLICATE_DETECTION).build())
        .enable(DeserializationFeature.FAIL_ON_TRAILING_TOKENS)
        .enable(DeserializationFeature.USE_BIG_DECIMAL_FOR_FLOATS);
    private static final Set<String> DEVICES = Set.of("xr-1", "xr-2", "xr-3", "xr-4");

    private TemperatureSample() { }

    public static void validateDevice(String device) throws TemperaturePlugin.InvalidSample {
        if (device == null || !DEVICES.contains(device)) throw new TemperaturePlugin.InvalidSample("Unknown device identity");
    }

    static JsonNode member(JsonNode object, String name) throws TemperaturePlugin.InvalidSample {
        if (object == null || !object.isObject()) return null;
        JsonNode selected = null;
        for (String key : new String[]{name, "openconfig-platform:" + name, "oc-platform:" + name}) {
            if (object.has(key)) {
                if (selected != null) throw new TemperaturePlugin.InvalidSample("Ambiguous field " + name);
                selected = object.get(key);
            }
        }
        return selected;
    }

    public static String normalize(String device, StringBuilder event) throws TemperaturePlugin.InvalidSample {
        validateDevice(device);
        if (event == null || event.length() == 0 || event.length() > 65536)
            throw new TemperaturePlugin.InvalidSample("Expected a JSON event of at most 64 KiB characters");
        try {
            JsonNode root = JSON.readTree(event.toString());
            JsonNode components = member(member(root, "components"), "component");
            if (components == null || !components.isArray()) throw new IllegalArgumentException("Missing component list");
            JsonNode chassis = null;
            for (JsonNode component : components) {
                JsonNode name = member(component, "name");
                if (name != null && name.isTextual() && "Chassis".equals(name.textValue())) {
                    if (chassis != null) throw new IllegalArgumentException("Duplicate Chassis component");
                    chassis = component;
                }
            }
            JsonNode instant = member(member(member(chassis, "state"), "temperature"), "instant");
            if (instant == null || !(instant.isTextual() || instant.isNumber()))
                throw new IllegalArgumentException("Missing numeric Chassis temperature instant");
            BigDecimal value = new BigDecimal(instant.asText());
            if (value.compareTo(BigDecimal.ZERO) < 0 || value.compareTo(new BigDecimal("120")) > 0
                    || value.stripTrailingZeros().scale() > 1)
                throw new IllegalArgumentException("Temperature outside 0..120 with 0.1 resolution");
            return JSON.writeValueAsString(JSON.createObjectNode().put("device", device).put("temp", value.setScale(1)));
        } catch (TemperaturePlugin.InvalidSample failure) {
            throw failure;
        } catch (Exception failure) {
            throw new TemperaturePlugin.InvalidSample("Malformed Chassis temperature: " + failure.getClass().getSimpleName());
        }
    }
}
