package lab.telemetry;

import com.tailf.packages.ned.plugin.telemetry.NedTelemetryPlugin;
import com.tailf.packages.ned.plugin.telemetry.NedTelemetryPluginManager;
import java.util.Map;
import java.util.UUID;
import java.util.concurrent.atomic.AtomicLong;

/** API-only ServiceLoader provider. Private Kafka/JSON classes load at init. */
public final class TemperaturePlugin implements NedTelemetryPlugin {
    public static final String NAME = "lab-temperature-kafka";
    private volatile Relay relay;
    private volatile NedTelemetryLogger log;
    private String device = "uninitialized";
    private final String instance = UUID.randomUUID().toString();
    private final AtomicLong received = new AtomicLong();
    private final AtomicLong acked = new AtomicLong();
    private final AtomicLong dropped = new AtomicLong();
    private final AtomicLong malformed = new AtomicLong();

    static { NedTelemetryPluginManager.registerPlugin(NAME, TemperaturePlugin.class); }

    public interface Relay {
        void init(String device, String instance, Map<String,String> params) throws Exception;
        Ack send(StringBuilder event) throws Exception;
        void shutdown();
    }
    public record Ack(String topic, int partition, long offset) { }
    public static final class InvalidSample extends Exception {
        public InvalidSample(String message) { super(message); }
    }

    @Override public PluginCapability getCapability() { return PluginCapability.INTERCEPT_TELEMETRY; }

    @Override public synchronized void init(String deviceName, NedTelemetryLogger logger,
                                            Map<String,String> params) throws Exception {
        log = logger;
        device = deviceName;
        ClassLoader context = Thread.currentThread().getContextClassLoader();
        Class<?> type;
        try {
            type = Class.forName("lab.telemetry.KafkaRelay", true,
                                 context == null ? getClass().getClassLoader() : context);
        } catch (ClassNotFoundException failure) {
            type = Class.forName("lab.telemetry.KafkaRelay", true, getClass().getClassLoader());
        }
        Relay next = Relay.class.cast(type.getConstructor().newInstance());
        next.init(deviceName, instance, params);
        Relay previous = relay;
        relay = next;
        if (previous != null) previous.shutdown();
    }

    // Package-private injection keeps failure/deadline tests independent of a broker.
    void useRelay(String deviceName, NedTelemetryLogger logger, Relay value) {
        device = deviceName;
        log = logger;
        relay = value;
    }

    @Override public boolean intercept(StringBuilder event) {
        long started = System.nanoTime();
        received.incrementAndGet();
        String outcome = "failed";
        Ack metadata = null;
        try {
            Relay active = relay;
            if (active == null) throw new IllegalStateException("Plugin is inactive");
            metadata = active.send(event);
            acked.incrementAndGet();
            outcome = "acked";
        } catch (InvalidSample failure) {
            malformed.incrementAndGet();
            dropped.incrementAndGet();
            outcome = "malformed";
            error(failure);
        } catch (Exception | LinkageError failure) {
            if (failure instanceof InterruptedException || failure.getClass().getName().equals(
                    "org.apache.kafka.common.errors.InterruptException")) Thread.currentThread().interrupt();
            dropped.incrementAndGet();
            error(failure);
        }
        stats(outcome, started, metadata);
        return false; // Success, failure, malformed input and shutdown all suppress NSO.
    }

    private void error(Throwable failure) {
        NedTelemetryLogger logger = log;
        if (logger != null) {
            String detail = String.valueOf(failure.getMessage()).replace('\n', ' ').replace('\r', ' ');
            logger.error("LAB_TEMP_FAILURE instance=" + instance + " device=" + device + " type="
                         + failure.getClass().getSimpleName() + " detail=" + detail.substring(0, Math.min(detail.length(), 256)));
        }
    }

    private void stats(String outcome, long started, Ack metadata) {
        NedTelemetryLogger logger = log;
        if (logger != null) logger.info("LAB_TEMP_STATS instance=" + instance + " device=" + device
            + " received=" + received.get() + " acked=" + acked.get() + " dropped=" + dropped.get()
            + " malformed=" + malformed.get() + " suppressed=" + received.get() + " outcome=" + outcome
            + " elapsed_ms=" + ((System.nanoTime() - started) / 1_000_000)
            + (metadata == null ? "" : " topic=" + metadata.topic() + " partition=" + metadata.partition() + " offset=" + metadata.offset()));
    }

    @Override public synchronized void shutdown() {
        Relay previous = relay;
        relay = null;
        try {
            if (previous != null) previous.shutdown();
        } catch (Exception | LinkageError failure) {
            error(failure);
        }
    }
}
