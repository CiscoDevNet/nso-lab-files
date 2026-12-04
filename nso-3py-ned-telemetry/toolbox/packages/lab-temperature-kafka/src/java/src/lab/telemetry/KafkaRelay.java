package lab.telemetry;

import java.time.Duration;
import java.util.Map;
import java.util.Properties;
import java.util.Set;
import java.util.concurrent.Future;
import java.util.concurrent.TimeUnit;
import java.util.concurrent.TimeoutException;
import org.apache.kafka.clients.producer.KafkaProducer;
import org.apache.kafka.clients.producer.Producer;
import org.apache.kafka.clients.producer.ProducerRecord;
import org.apache.kafka.clients.producer.RecordMetadata;
import org.apache.kafka.common.serialization.StringSerializer;

/** One synchronous in-flight send; no application queue or fallback delivery. */
public final class KafkaRelay implements TemperaturePlugin.Relay {
    private volatile Producer<String,String> producer;
    private String device;
    private String topic;

    public KafkaRelay() { }
    KafkaRelay(Producer<String,String> producer, String device, String topic) {
        this.producer = producer;
        this.device = device;
        this.topic = topic;
    }

    @Override public void init(String device, String instance, Map<String,String> params) throws Exception {
        if (params == null || !Set.of("broker-port", "topic").containsAll(params.keySet()))
            throw new IllegalArgumentException("Only broker-port and topic parameters are supported");
        int port = Integer.parseInt(params.getOrDefault("broker-port", "9092"));
        String topic = params.getOrDefault("topic", "nso-lab-temperature");
        if (port < 1 || port > 65535 || !topic.matches("[A-Za-z0-9][A-Za-z0-9._-]{0,99}"))
            throw new IllegalArgumentException("Invalid local broker port or topic");
        // Validate trusted device identity before starting a producer thread.
        TemperatureSample.validateDevice(device);
        Properties config = new Properties();
        config.put("bootstrap.servers", "127.0.0.1:" + port);
        config.put("client.id", "lab-temperature-" + device + "-" + instance);
        config.put("key.serializer", StringSerializer.class.getName());
        config.put("value.serializer", StringSerializer.class.getName());
        config.put("acks", "all");
        config.put("enable.idempotence", "true");
        config.put("max.in.flight.requests.per.connection", "1");
        config.put("retries", "1");
        config.put("max.block.ms", "100");
        config.put("request.timeout.ms", "400");
        config.put("delivery.timeout.ms", "800");
        config.put("linger.ms", "0");
        config.put("buffer.memory", "65536");
        config.put("batch.size", "1024");
        config.put("max.request.size", "4096");
        config.put("compression.type", "none");
        this.device = device;
        this.topic = topic;
        this.producer = new KafkaProducer<>(config);
    }

    @Override public TemperaturePlugin.Ack send(StringBuilder event) throws Exception {
        long deadline = System.nanoTime() + TimeUnit.SECONDS.toNanos(1);
        String value = TemperatureSample.normalize(device, event);
        Producer<String,String> active = producer;
        if (active == null) throw new IllegalStateException("Producer is closed");
        Future<RecordMetadata> future = active.send(new ProducerRecord<>(topic, null,
            System.currentTimeMillis(), device, value));
        long remaining = deadline - System.nanoTime();
        if (remaining <= 0) throw new TimeoutException("One-second send budget exhausted");
        RecordMetadata metadata = future.get(remaining, TimeUnit.NANOSECONDS);
        return new TemperaturePlugin.Ack(metadata.topic(), metadata.partition(), metadata.offset());
    }

    @Override public void shutdown() {
        Producer<String,String> active = producer;
        producer = null;
        boolean interrupted = Thread.interrupted();
        try {
            if (active != null) active.close(Duration.ofMillis(300));
        } catch (org.apache.kafka.common.errors.InterruptException failure) {
            interrupted = true;
            Thread.interrupted();
            // NSO can interrupt a worker again during subscription teardown.
            // Force cancellation without another grace wait in that case.
            active.close(Duration.ZERO);
        } finally {
            if (interrupted) Thread.currentThread().interrupt();
        }
    }
}
