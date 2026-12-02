// KWARD M0 spike: create a KWin virtual output and capture it with GStreamer.
//
// This talks the KWin-private zkde_screencast_unstable_v1 protocol directly so we
// can see whether a plain Wayland client (not KWin itself) is allowed to create a
// virtual output and whether the PipeWire node is reachable from the same process.

#include <wayland-client.h>

#include <gst/gst.h>
#include <gst/app/gstappsink.h>

#include <algorithm>
#include <csignal>
#include <atomic>
#include <cerrno>
#include <chrono>
#include <cstdint>
#include <cstdio>
#include <cstring>
#include <iostream>
#include <string>
#include <thread>
#include <mutex>
#include <deque>

#include <sys/prctl.h>

#include "zkde-screencast-unstable-v1-client-protocol.h"

namespace {

int g_width = 1920;
int g_height = 1200;
std::string g_outputName = "KWARD-Spike";
constexpr const char *kOutputDescription = "KWARD virtual monitor";
constexpr const char *kOutputFile = "/tmp/kward-spike.h264";
int g_initialFps = 60;
int g_initialBitrate = 12000;
std::string g_format = "annexb";

wl_display *g_display = nullptr;
zkde_screencast_unstable_v1 *g_screencast = nullptr;
zkde_screencast_stream_unstable_v1 *g_stream = nullptr;

std::atomic<bool> g_created{false};
std::atomic<bool> g_failed{false};
std::atomic<bool> g_running{true};
bool g_stdoutMode = false;
GstElement *g_encoder = nullptr;
uint32_t g_node = 0;
uint64_t g_serial = 0;

void onGlobal(void *, wl_registry *registry, uint32_t name, const char *interface, uint32_t version)
{
    if (std::strcmp(interface, zkde_screencast_unstable_v1_interface.name) != 0) {
        return;
    }
    const uint32_t bindVersion = std::min<uint32_t>(version, 6);
    g_screencast = static_cast<zkde_screencast_unstable_v1 *>(
        wl_registry_bind(registry, name, &zkde_screencast_unstable_v1_interface, bindVersion));
    std::fprintf(stderr, "[kward] bound %s v%u name=%s size=%dx%d\n", interface, bindVersion, g_outputName.c_str(), g_width, g_height);
}

void onGlobalRemove(void *, wl_registry *, uint32_t)
{
}

void onClosed(void *, zkde_screencast_stream_unstable_v1 *)
{
    std::fprintf(stderr, "[kward] stream closed\n");
    g_running = false;
}

void onCreated(void *, zkde_screencast_stream_unstable_v1 *, uint32_t node)
{
    g_node = node;
    g_created = true;
    std::fprintf(stderr, "[kward] stream created, node=%u\n", node);
}

void onFailed(void *, zkde_screencast_stream_unstable_v1 *, const char *error)
{
    g_failed = true;
    std::fprintf(stderr, "[kward] stream failed: %s\n", error ? error : "(null)");
}

void onSerial(void *, zkde_screencast_stream_unstable_v1 *, uint32_t hi, uint32_t lo)
{
    g_serial = (static_cast<uint64_t>(hi) << 32) | lo;
    std::fprintf(stderr, "[kward] stream serial=%llu\n", static_cast<unsigned long long>(g_serial));
}

const zkde_screencast_stream_unstable_v1_listener kStreamListener = {
    onClosed,
    onCreated,
    onFailed,
    onSerial,
};

void dispatchThread()
{
    while (g_running) {
        if (wl_display_dispatch(g_display) < 0) {
            std::fprintf(stderr, "[kward] wayland dispatch failed: %s\n", std::strerror(errno));
            break;
        }
    }
}

std::atomic<int> g_targetFps{60};
std::atomic<int> g_frameAccumulator{0};
GstPad *g_probePad = nullptr;

std::mutex g_wallMutex;
std::deque<uint64_t> g_wallQueue;
std::atomic<uint64_t> g_tsHits{0};
std::atomic<uint64_t> g_tsMisses{0};

uint64_t wallNowUs()
{
    return static_cast<uint64_t>(std::chrono::duration_cast<std::chrono::microseconds>(
        std::chrono::system_clock::now().time_since_epoch()).count());
}

bool containsKeyNal(const guint8 *data, gsize size)
{
    for (gsize i = 0; i + 4 < size; ++i) {
        if (data[i] == 0 && data[i + 1] == 0 && data[i + 2] == 1) {
            const int type = data[i + 3] & 0x1f;
            if (type == 5 || type == 7) {
                return true;
            }
        }
        if (data[i] == 0 && data[i + 1] == 0 && data[i + 2] == 0 && data[i + 3] == 1) {
            const int type = data[i + 4] & 0x1f;
            if (type == 5 || type == 7) {
                return true;
            }
        }
    }
    return false;
}

GstFlowReturn onNewSample(GstAppSink *sink, gpointer)
{
    GstSample *sample = gst_app_sink_pull_sample(sink);
    if (!sample) {
        return GST_FLOW_ERROR;
    }

    GstBuffer *buffer = gst_sample_get_buffer(sample);
    GstMapInfo map;
    if (!gst_buffer_map(buffer, &map, GST_MAP_READ)) {
        gst_sample_unref(sample);
        return GST_FLOW_ERROR;
    }

    const bool keyframe = containsKeyNal(map.data, map.size);
    const guint64 pts = GST_BUFFER_PTS(buffer);
    const uint64_t ptsUs = GST_CLOCK_TIME_IS_VALID(pts) ? static_cast<uint64_t>(pts / 1000) : 0;
    uint64_t wallUs = 0;
    {
        std::lock_guard<std::mutex> lock(g_wallMutex);
        if (!g_wallQueue.empty()) {
            wallUs = g_wallQueue.front();
            g_wallQueue.pop_front();
        }
    }
    if (wallUs == 0) {
        wallUs = wallNowUs();
        g_tsMisses++;
    } else {
        g_tsHits++;
    }
    if ((g_tsHits.load() + g_tsMisses.load()) % 120 == 0) {
        std::fprintf(stderr, "[kward] timestamp map hits=%llu misses=%llu\n",
                     static_cast<unsigned long long>(g_tsHits.load()),
                     static_cast<unsigned long long>(g_tsMisses.load()));
    }
    const uint8_t flags = keyframe ? 0x01 : 0x00;
    const uint32_t length = static_cast<uint32_t>(map.size);

    std::fwrite(&length, sizeof(length), 1, stdout);
    std::fwrite(&ptsUs, sizeof(ptsUs), 1, stdout);
    std::fwrite(&wallUs, sizeof(wallUs), 1, stdout);
    std::fwrite(&flags, sizeof(flags), 1, stdout);
    if (length > 0) {
        std::fwrite(map.data, 1, length, stdout);
    }
    std::fflush(stdout);

    gst_buffer_unmap(buffer, &map);
    gst_sample_unref(sample);
    return GST_FLOW_OK;
}

GstPadProbeReturn fpsProbe(GstPad *, GstPadProbeInfo *info, gpointer)
{
    (void)info;
    constexpr int kSourceFps = 60;
    const int target = std::max(1, g_targetFps.load());
    const int accumulated = g_frameAccumulator.load() + target;
    if (accumulated >= kSourceFps) {
        g_frameAccumulator = accumulated - kSourceFps;
        {
            std::lock_guard<std::mutex> lock(g_wallMutex);
            if (g_wallQueue.size() > 240) {
                g_wallQueue.pop_front();
            }
            g_wallQueue.push_back(wallNowUs());
        }
        return GST_PAD_PROBE_OK;
    }
    g_frameAccumulator = accumulated;
    return GST_PAD_PROBE_DROP;
}

void stdinControlThread()
{
    std::string line;
    while (std::getline(std::cin, line)) {
        auto readInt = [&line](const char *key) -> int {
            const auto position = line.find(key);
            if (position == std::string::npos) {
                return 0;
            }
            const char *start = line.c_str() + position + std::strlen(key);
            while (*start != '\0' && (*start < '0' || *start > '9') && *start != '-') {
                ++start;
            }
            return std::atoi(start);
        };

        const int maxFps = readInt("\"maxFps\":");
        const int bitrate = readInt("\"bitrate\":");
        if (maxFps > 0) {
            g_targetFps = maxFps;
            g_frameAccumulator = 0;
            std::fprintf(stderr, "[kward] control: maxFps=%d\n", maxFps);
        }
        if (bitrate > 0 && g_encoder) {
            g_object_set(g_encoder, "bitrate", static_cast<guint>(bitrate), nullptr);
            std::fprintf(stderr, "[kward] control: bitrate=%d kbps\n", bitrate);
        }
    }
    std::fprintf(stderr, "[kward] control stdin closed\n");
}

bool buildStreamOnce(const std::string &source)
{
    std::string description = "pipewiresrc " + source + " do-timestamp=true"
        " ! vapostproc name=conv"
        " ! vah264enc name=encoder bitrate=" + std::to_string(g_initialBitrate)
        + " rate-control=cbr key-int-max=30 target-usage=7"
        " ! h264parse config-interval=-1";
    if (g_format == "mse") {
        description += " ! mp4mux fragment-duration=100 streamable=true"
                       " ! appsink name=sink emit-signals=true max-buffers=4 drop=false sync=false";
    } else {
        description += " ! appsink name=sink emit-signals=true max-buffers=2 drop=true sync=false";
    }

    std::fprintf(stderr, "[kward] streaming pipeline: %s\n", description.c_str());

    GError *error = nullptr;
    GstElement *pipeline = gst_parse_launch(description.c_str(), &error);
    if (!pipeline) {
        std::fprintf(stderr, "[kward] pipeline parse error: %s\n", error ? error->message : "unknown");
        if (error) {
            g_error_free(error);
        }
        return false;
    }

    GstElement *appsink = gst_bin_get_by_name(GST_BIN(pipeline), "sink");
    GstElement *conv = gst_bin_get_by_name(GST_BIN(pipeline), "conv");
    g_encoder = gst_bin_get_by_name(GST_BIN(pipeline), "encoder");
    if (!appsink || !conv || !g_encoder) {
        std::fprintf(stderr, "[kward] pipeline elements missing\n");
        gst_object_unref(pipeline);
        return false;
    }

    g_probePad = gst_element_get_static_pad(conv, "src");
    if (!g_probePad) {
        std::fprintf(stderr, "[kward] vapostproc src pad missing\n");
        gst_object_unref(appsink);
        gst_object_unref(conv);
        gst_object_unref(pipeline);
        return false;
    }
    g_frameAccumulator = 0;
    gst_pad_add_probe(g_probePad, GST_PAD_PROBE_TYPE_BUFFER, fpsProbe, nullptr, nullptr);
    g_signal_connect(appsink, "new-sample", G_CALLBACK(onNewSample), nullptr);

    if (gst_element_set_state(pipeline, GST_STATE_PLAYING) == GST_STATE_CHANGE_FAILURE) {
        std::fprintf(stderr, "[kward] failed to start streaming pipeline\n");
        gst_object_unref(g_probePad);
        g_probePad = nullptr;
        gst_object_unref(appsink);
        gst_object_unref(conv);
        gst_object_unref(pipeline);
        g_encoder = nullptr;
        return false;
    }

    std::fprintf(stderr, "[kward] streaming to stdout format=%s\n", g_format.c_str());
    GMainLoop *loop = g_main_loop_new(nullptr, FALSE);
    g_main_loop_run(loop);
    g_main_loop_unref(loop);

    gst_element_set_state(pipeline, GST_STATE_NULL);
    gst_object_unref(g_probePad);
    g_probePad = nullptr;
    gst_object_unref(appsink);
    gst_object_unref(conv);
    gst_object_unref(pipeline);
    g_encoder = nullptr;
    return true;
}

bool runStream(const std::string &source)
{
    std::thread(stdinControlThread).detach();
    return buildStreamOnce(source);
}

bool runPipeline(const std::string &source, const std::string &filter)
{
    std::string description = "pipewiresrc " + source + " num-buffers=120 do-timestamp=true";
    if (!filter.empty()) {
        description += " ! " + filter;
    }
    description += " ! vah264enc bitrate=12000 rate-control=cbr key-int-max=30 target-usage=7"
        " ! h264parse config-interval=-1"
        " ! filesink location=" + std::string(kOutputFile);

    std::fprintf(stderr, "[kward] pipeline: %s\n", description.c_str());

    GError *error = nullptr;
    GstElement *pipeline = gst_parse_launch(description.c_str(), &error);
    if (!pipeline) {
        std::fprintf(stderr, "[kward] pipeline parse error: %s\n", error ? error->message : "unknown");
        if (error) {
            g_error_free(error);
        }
        return false;
    }

    GstBus *bus = gst_element_get_bus(pipeline);
    if (gst_element_set_state(pipeline, GST_STATE_PLAYING) == GST_STATE_CHANGE_FAILURE) {
        std::fprintf(stderr, "[kward] failed to start pipeline\n");
        GstMessage *failure = gst_bus_timed_pop_filtered(bus, 3 * GST_SECOND, GST_MESSAGE_ERROR);
        if (failure) {
            GError *pipelineError = nullptr;
            gchar *debug = nullptr;
            gst_message_parse_error(failure, &pipelineError, &debug);
            std::fprintf(stderr, "[kward] start error: %s\n", pipelineError ? pipelineError->message : "unknown");
            if (debug) {
                std::fprintf(stderr, "[kward] start debug: %s\n", debug);
            }
            g_clear_error(&pipelineError);
            g_free(debug);
            gst_message_unref(failure);
        }
        gst_element_set_state(pipeline, GST_STATE_NULL);
        gst_object_unref(bus);
        gst_object_unref(pipeline);
        return false;
    }
    GstMessage *message = gst_bus_timed_pop_filtered(
        bus, 10 * GST_SECOND, static_cast<GstMessageType>(GST_MESSAGE_ERROR | GST_MESSAGE_EOS));

    bool ok = false;
    if (message) {
        if (GST_MESSAGE_TYPE(message) == GST_MESSAGE_ERROR) {
            GError *pipelineError = nullptr;
            gchar *debug = nullptr;
            gst_message_parse_error(message, &pipelineError, &debug);
            std::fprintf(stderr, "[kward] pipeline error: %s\n", pipelineError ? pipelineError->message : "unknown");
            if (debug) {
                std::fprintf(stderr, "[kward] pipeline debug: %s\n", debug);
            }
            g_clear_error(&pipelineError);
            g_free(debug);
        } else {
            std::fprintf(stderr, "[kward] pipeline EOS\n");
            ok = true;
        }
        gst_message_unref(message);
    } else {
        std::fprintf(stderr, "[kward] pipeline timeout, sending EOS\n");
        gst_element_send_event(pipeline, gst_event_new_eos());
        ok = true;
    }

    gst_element_set_state(pipeline, GST_STATE_NULL);
    gst_object_unref(bus);
    gst_object_unref(pipeline);
    return ok;
}

} // namespace

int main(int argc, char **argv)
{
    prctl(PR_SET_PDEATHSIG, SIGTERM);
    for (int i = 1; i < argc; ++i) {
        if (std::strcmp(argv[i], "--stdout") == 0) {
            g_stdoutMode = true;
        } else if (std::strcmp(argv[i], "--width") == 0 && i + 1 < argc) {
            g_width = std::atoi(argv[++i]);
        } else if (std::strcmp(argv[i], "--height") == 0 && i + 1 < argc) {
            g_height = std::atoi(argv[++i]);
        } else if (std::strcmp(argv[i], "--name") == 0 && i + 1 < argc) {
            g_outputName = argv[++i];
        } else if (std::strcmp(argv[i], "--max-fps") == 0 && i + 1 < argc) {
            g_initialFps = std::atoi(argv[++i]);
        } else if (std::strcmp(argv[i], "--bitrate") == 0 && i + 1 < argc) {
            g_initialBitrate = std::atoi(argv[++i]);
        } else if (std::strcmp(argv[i], "--format") == 0 && i + 1 < argc) {
            g_format = argv[++i];
        }
    }
    g_width = std::max(320, std::min(4096, g_width));
    g_height = std::max(240, std::min(2400, g_height));
    g_initialFps = std::max(1, std::min(120, g_initialFps));
    g_initialBitrate = std::max(1000, std::min(40000, g_initialBitrate));
    if (g_format != "mse") {
        g_format = "annexb";
    }
    g_targetFps = g_initialFps;
    gst_init(&argc, &argv);

    g_display = wl_display_connect(nullptr);
    if (!g_display) {
        std::fprintf(stderr, "[kward] cannot connect to Wayland display\n");
        return 1;
    }

    wl_registry *registry = wl_display_get_registry(g_display);
    const wl_registry_listener registryListener = {onGlobal, onGlobalRemove};
    wl_registry_add_listener(registry, &registryListener, nullptr);
    wl_display_roundtrip(g_display);

    if (!g_screencast) {
        std::fprintf(stderr, "[kward] compositor does not expose zkde_screencast_unstable_v1\n");
        return 2;
    }

    g_stream = zkde_screencast_unstable_v1_stream_virtual_output_with_description(
        g_screencast,
        g_outputName.c_str(),
        kOutputDescription,
        g_width,
        g_height,
        wl_fixed_from_double(1.0),
        2 /* embedded cursor: KWin renders the pointer into the stream */);
    if (!g_stream) {
        std::fprintf(stderr, "[kward] failed to request virtual output\n");
        return 3;
    }
    zkde_screencast_stream_unstable_v1_add_listener(g_stream, &kStreamListener, nullptr);
    wl_display_flush(g_display);

    const auto deadline = std::chrono::steady_clock::now() + std::chrono::seconds(5);
    while (!g_created && !g_failed && std::chrono::steady_clock::now() < deadline) {
        if (wl_display_dispatch(g_display) < 0) {
            std::fprintf(stderr, "[kward] wayland dispatch failed while waiting: %s\n", std::strerror(errno));
            return 4;
        }
    }

    if (!g_created) {
        std::fprintf(stderr, "[kward] virtual output was not created (failed=%d)\n", g_failed.load());
        return 5;
    }

    std::thread dispatch(dispatchThread);

    const std::string source = g_serial != 0
        ? "target-object=" + std::to_string(g_serial)
        : "path=" + std::to_string(g_node);

    if (g_stdoutMode) {
        std::thread dispatch(dispatchThread);
        const bool ok = runStream(source);
        g_running = false;
        zkde_screencast_stream_unstable_v1_close(g_stream);
        wl_display_flush(g_display);
        dispatch.detach();
        return ok ? 0 : 7;
    }

    struct Attempt {
        const char *name;
        std::string source;
        const char *filter;
    };
    const Attempt attempts[] = {
        {"serial/system-memory", source, "video/x-raw,format=NV12"},
        {"node/system-memory", "path=" + std::to_string(g_node), "video/x-raw,format=NV12"},
        {"serial/dmabuf", source, "video/x-raw(memory:DMABuf),format=DMA_DRM"},
        {"serial/vapostproc", source, "vapostproc"},
        {"serial/videoconvert", source, "videoconvert"},
        {"serial/default", source, ""},
    };

    bool ok = false;
    for (const auto &attempt : attempts) {
        std::fprintf(stderr, "[kward] trying %s\n", attempt.name);
        if (runPipeline(attempt.source, attempt.filter)) {
            ok = true;
            break;
        }
    }

    g_running = false;
    zkde_screencast_stream_unstable_v1_close(g_stream);
    wl_display_flush(g_display);
    dispatch.detach();

    std::fprintf(stderr, "[kward] done, file=%s ok=%d\n", kOutputFile, ok ? 1 : 0);
    return ok ? 0 : 6;
}
