#include "cw.h"
#include "doppler.h"
#include "ft8_rx.h"
#include "ft8_ldpc.h"
#include "gnss.h"
#include "goertzel.h"
#include "spectrum.h"

#include "encode.h"
#include "message.h"
#include "sgp.h"

#include <assert.h>
#include <math.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>

#if K10_FEATURE_CW || K10_FEATURE_FT8
static const double pi = 3.141592653589793;

static void test_audio_coefficients(void)
{
    /* FT8 的全部半格和 CW 的全部整数音调均与主机 libm 的 Q14 舍入结果比较。 */
    for (unsigned bin = 64; bin <= 1023; ++bin) {
        double hz = bin * 3.125;
        int32_t q = goertzel_coefficient(hz, 8000);
        assert(q == lround(32768.0 * cos(2 * pi * hz / 8000.0)));
        assert(q >= INT16_MIN && q <= INT16_MAX);
    }
    for (unsigned hz = 150; hz <= 1300; ++hz)
        assert(goertzel_coefficient(hz, 8000) == lround(32768.0 * cos(2 * pi * hz / 8000.0)));
}
#endif

#if K10_FEATURE_DOPPLER || K10_FEATURE_FT8 || K10_FEATURE_APRS
static bool nmea(struct gnss_receiver *rx, const char *payload, uint32_t ms)
{
    unsigned xor = 0;
    gnss_feed(rx, '$', ms);
    for (const char *p = payload; *p; ++p) {
        xor ^= (unsigned char)*p;
        gnss_feed(rx, *p, ms);
    }
    char suffix[6];
    snprintf(suffix, sizeof(suffix), "*%02X\r\n", xor & 0xffu);
    bool accepted = false;
    for (const char *p = suffix; *p; ++p) {
        accepted |= gnss_feed(rx, *p, ms);
    }
    return accepted;
}

static void test_gnss(void)
{
    struct gnss_receiver rx = {0};
    struct gnss_fix fix;
    assert(!gnss_snapshot(&rx, 0, &fix));
    assert(nmea(&rx, "GNGGA,123519,4807.038,N,01131.000,E,1,08,0.9,545.4,M,46.9,M,,", UINT32_MAX - 200));
    assert(!gnss_snapshot(&rx, 0, &fix));
    assert(nmea(&rx, "GNRMC,123519.25,A,4807.038,N,01131.000,E,0,0,291124,,,A", UINT32_MAX - 199));
    assert(gnss_snapshot(&rx, 50, &fix));
    assert(fabs(fix.latitude_deg - 48.1173) < 1e-7);
    assert(fabs(fix.longitude_deg - 11.516666667) < 1e-7);
    assert(fix.has_altitude && fabs(fix.altitude_m - 592.3) < 1e-7);
    assert(fabs(fix.utc_s - 1732883719.5) < 1e-6);
    const char corrupt[] = "$GNRMC,123520,V,,,,,,,291124,,,N*00\r\n";
    for (unsigned i = 0; i < sizeof(corrupt) - 1; ++i) {
        assert(!gnss_feed(&rx, corrupt[i], 51));
    }
    assert(gnss_snapshot(&rx, 52, &fix));
    assert(!gnss_snapshot(&rx, 3500, &fix));
    assert(!nmea(&rx, "GNRMC,123519,A,4860.000,N,01131.000,E,0,0,290224,,,A", 3600));
    assert(!nmea(&rx, "GNRMC,123519,A,4807.038,N,01131.000,E,0,0,290223,,,A", 3600));
    assert(nmea(&rx, "GPRMC,123519,A,3357.100,S,15111.550,E,0,0,290224,,,A", 3700));
    assert(gnss_snapshot(&rx, 3700, &fix));
    assert(fix.latitude_deg < -33 && fix.longitude_deg > 151 && !fix.has_altitude);
    assert(nmea(&rx, "GNRMC,123520,V,,,,,,,290224,,,N", 3800));
    assert(!gnss_snapshot(&rx, 3800, &fix));
    puts("GNSS RMC/GGA UTC, invalid fix, altitude, clock wrap: OK");
}

#endif

#if K10_FEATURE_DOPPLER
static void tle_finish(char *line)
{
    assert(strlen(line) == 69);
    unsigned sum = 0;
    for (unsigned i = 0; i < 68; ++i) {
        if (line[i] >= '0' && line[i] <= '9') {
            sum += (unsigned)(line[i] - '0');
        }
        sum += line[i] == '-';
    }
    line[68] = (char)('0' + sum % 10u);
}

static void test_doppler(void)
{
    char line1[] = "1 06251U 62025E   06176.82412014  .00008885  00000-0  12808-3 0  3980";
    char line2[] = "2 06251  58.0579  54.0425 0030035 139.1568 221.1854 15.56387291  6770";
    tle_finish(line1); tle_finish(line2);
    struct doppler_satellite satellite;
    assert(doppler_read_tle(line1, line2, &satellite));
    assert(fabs(satellite.drag - 0.00012808) < 1e-12);
    assert(fabs(satellite.epoch_utc_s - 1151264803.980096) < 1e-5);
    struct gnss_fix fix = {.latitude_deg = 31.23, .longitude_deg = 121.47, .altitude_m = 39,
                           .has_altitude = true, .utc_s = satellite.epoch_utc_s + 2880 * 60};
    const uint32_t nominal = 435000000;
    struct doppler_look center, before, after;
    assert(doppler_calculate(&satellite, &fix, nominal, &center));
    /* Independent Vallado sgp4 2.25 at the same UTC and WGS84 location.
     * The compact SGP4 kernel has a small propagation error. */
    assert(fabs(center.azimuth_deg - 49.243555) < 0.01);
    assert(fabs(center.elevation_deg - (-37.541343)) < 0.01);
    assert(fabs(center.range_km - 8410.629138) < 0.5);
    assert(abs(center.shift_hz - (-1309)) <= 5);
    fix.utc_s -= 0.5;
    assert(doppler_calculate(&satellite, &fix, nominal, &before));
    fix.utc_s += 1;
    assert(doppler_calculate(&satellite, &fix, nominal, &after));
    double derivative = after.range_km - before.range_km;
    assert(fabs(derivative - center.range_rate_km_s) < 0.025);
    assert(fabs(center.shift_hz + nominal * derivative / 299792.458) < 37);
    assert((center.range_rate_km_s > 0) == (center.receive_hz < nominal));
    assert((center.range_rate_km_s > 0) != (center.shift_hz > 0));
    /* Legacy 06251 propagation near the tracking age limit. This checks
     * the grouping of the long-period drag terms after the stage split. */
    tle_data tle = {
        .drag = satellite.drag, .inclination = satellite.inclination_deg,
        .r_node_ascension = satellite.ascending_node_deg, .eccentricity = satellite.eccentricity,
        .perigee_arg = satellite.perigee_deg, .mean_anomaly = satellite.mean_anomaly_deg,
        .rev_per_day = satellite.rev_per_day,
    };
    sgp_result far = sgp4(&tle, 20159.0);
    assert(fabs(far.r.x - 6521.18239988) < 0.00002);
    assert(fabs(far.r.y - (-1442.06853373)) < 0.00002);
    assert(fabs(far.r.z - (-1269.78569962)) < 0.00002);
    tle.inclination = 179.999;
    far = sgp4(&tle, 20159.0);
    assert(fabs(far.r.x - 6781.45655765) < 0.00002);
    assert(fabs(far.r.y - (-372.40476643)) < 0.00002);
    assert(fabs(far.r.z - 0.01961967) < 0.00002);
    /* Range rate changes sign over the orbit. */
    bool approaching = false, receding = false;
    for (unsigned i = 0; i < 95; ++i) {
        fix.utc_s += 60;
        assert(doppler_calculate(&satellite, &fix, nominal, &after));
        approaching |= after.shift_hz > 0;
        receding |= after.shift_hz < 0;
    }
    assert(approaching && receding);
    satellite.eccentricity = 0;
    assert(doppler_calculate(&satellite, &fix, nominal, &after));
    satellite.rev_per_day = 1;
    assert(!doppler_calculate(&satellite, &fix, nominal, &after));
    line2[68] ^= 1;
    assert(!doppler_read_tle(line1, line2, &satellite));
    printf("Doppler %.3f deg az, %.3f deg el, %.3f km, %+.0f Hz, range derivative: OK\n",
           center.azimuth_deg, center.elevation_deg, center.range_km, (double)center.shift_hz);
}

#endif

#if K10_FEATURE_BK_SPECTRUM || K10_FEATURE_SI4732
struct test_radio {
    uint32_t hz, fail_tune, now;
    uint8_t peak;
    bool fail_rssi;
};

static bool tune(void *context, uint32_t hz)
{
    struct test_radio *radio = context;
    return hz == radio->fail_tune ? false : (radio->hz = hz, true);
}

static bool rssi(void *context, uint8_t *value)
{
    const struct test_radio *radio = context;
    *value = radio->hz == 145012500 ? radio->peak : 6;
    return !radio->fail_rssi;
}

static bool tune_dot(void *context, uint32_t hz)
{
    struct test_radio *radio = context;
    radio->now += 3;
    return tune(context, hz);
}

static uint32_t spectrum_clock(void *context)
{
    return ((struct test_radio *)context)->now;
}

static enum spectrum_status sweep_at(struct spectrum_scan *scan, struct test_radio *radio, uint32_t now)
{
    radio->now = now;
    return spectrum_step(scan, now);
}

static void test_spectrum(void)
{
    struct test_radio radio = {.hz = 146000000, .peak = 75};
    const struct spectrum_radio io = {.context = &radio, .tune_rx_hz = tune, .read_rssi = rssi,
                                      .tune_point_hz = tune_dot, .millis = spectrum_clock};
    struct spectrum_scan scan = {0};
    assert(spectrum_begin(&scan, io, 145000000, 12500, 8, 2, radio.hz));
    assert(!spectrum_begin(&scan, io, 145000000, 12500, 8, 2, radio.hz));
    assert(sweep_at(&scan, &radio, UINT32_MAX - 4u) == SPECTRUM_RUNNING);
    assert(scan.tuned_ms == UINT32_MAX - 1u);
    assert(sweep_at(&scan, &radio, UINT32_MAX) == SPECTRUM_RUNNING && scan.completed == 0);
    assert(sweep_at(&scan, &radio, 0) == SPECTRUM_RUNNING && scan.completed == 1);
    assert(radio.hz == 145012500);
    for (uint32_t t = radio.now + 1; t <= 40; t = radio.now + 1) {
        sweep_at(&scan, &radio, t);
    }
    assert(scan.status == SPECTRUM_COMPLETE && scan.frame_ready && scan.strength[1] == 75);
    assert(radio.hz == 146000000 && scan.marker == 1 && scan.noise == 6);
    uint8_t frame[1024], next[1024];
    memset(frame, 0xa5, sizeof(frame));
    spectrum_draw(&scan, frame, scan.marker);
    assert(frame[0] == 0xa5 && frame[1023] == 0xa5 && (frame[6 * 128 + 18] & 0xc0u) == 0xc0u);
    radio.peak = 6;
    assert(spectrum_repeat(&scan) && scan.frame_ready && scan.peak[1] == 75);
    sweep_at(&scan, &radio, 41);
    sweep_at(&scan, &radio, 46);
    assert(scan.completed == 1);
    memset(next, 0xa5, sizeof(next));
    spectrum_draw(&scan, next, scan.marker);
    assert(memcmp(frame, next, sizeof(frame)) == 0);
    for (uint32_t t = radio.now + 1; t <= 85; t = radio.now + 1) {
        sweep_at(&scan, &radio, t);
    }
    assert(scan.status == SPECTRUM_COMPLETE && scan.peak[1] == 75 && scan.strength[1] < 75);
    assert(scan.marker == scan.bins / 2);
    assert(spectrum_stop(&scan) == SPECTRUM_IDLE && spectrum_repeat(&scan));
    sweep_at(&scan, &radio, 90);
    radio.fail_rssi = true;
    radio.fail_tune = 146000000;
    assert(sweep_at(&scan, &radio, 95) == SPECTRUM_RESTORE_ERROR);
    assert(scan.frame_ready && scan.peak[1] == 75);
    assert(!spectrum_begin(&scan, io, 145000000, 12500, 8, 2, 146000000));
    radio.fail_tune = 0;
    assert(spectrum_stop(&scan) == SPECTRUM_IDLE && radio.hz == 146000000);
    assert(spectrum_begin(&scan, io, 145000000, 12500, 8, 2, radio.hz));
    sweep_at(&scan, &radio, 96);
    assert(sweep_at(&scan, &radio, 101) == SPECTRUM_IO_ERROR && radio.hz == 146000000);
    puts("Spectrum post-tune settle, complete traces, peak hold, clock wrap and RX restoration: OK");
}

#endif

#if K10_FEATURE_CW
struct cw_text {
    unsigned used;
    char text[32];
};

static void cw_char(void *context, char glyph)
{
    struct cw_text *text = context;
    assert(text->used + 1 < sizeof(text->text));
    text->text[text->used++] = glyph;
}

static void cw_tone(struct cw_decoder *cw, bool key, unsigned samples, unsigned tone)
{
    int16_t buffer[67];
    static unsigned elapsed;
    for (unsigned i = 0; i < samples;) {
        unsigned count = 0;
        for (; count < sizeof(buffer) / sizeof(*buffer) && i < samples; ++i, ++count, ++elapsed) {
            double phase = 2 * pi * elapsed / 8000;
            buffer[count] = (int16_t)((key ? 6900 * sin(tone * phase) : 0) + 400 * cos(1180 * phase));
        }
        cw_feed(cw, buffer, count);
    }
}

static void test_cw(unsigned tone, unsigned wpm)
{
    struct cw_decoder cw;
    struct cw_text text = {0};
    const char *message[] = {"-.-.", "--.-", " ", "...", "---", "...", ".----", "..--.."};
    unsigned dit = (8000 * 1200) / (1000 * wpm);
    assert(cw_start(&cw, (uint16_t)tone, (uint8_t)wpm, cw_char, &text));
    cw_tone(&cw, false, 10 * dit + 73, tone);
    for (unsigned letter = 0; letter < sizeof(message) / sizeof(*message); ++letter) {
        if (*message[letter] == ' ') {
            cw_tone(&cw, false, 4 * dit, tone);
            continue;
        }
        for (const char *symbol = message[letter]; *symbol; ++symbol) {
            cw_tone(&cw, true, (*symbol == '.' ? dit : 3 * dit) + 7, tone);
            cw_tone(&cw, false, dit - 7, tone);
        }
        cw_tone(&cw, false, 2 * dit, tone);
    }
    cw_tone(&cw, false, 2 * dit, tone);
    assert(strcmp(text.text, "CQ SOS1?") == 0);
    printf("CW %u WPM / %u Hz: %s\n", wpm, tone, text.text);
}

#endif

#if K10_FEATURE_FT8
struct ft8_text {
    const char *expected;
    unsigned frequency;
    bool found;
};

static void ft8_message(void *context, const struct ft8_rx_message *message)
{
    struct ft8_text *want = context;
    double hz = message->frequency_eighth_hz / 8.0;
    printf("FT8 %+d ms %7.3f Hz %3d: %s\n", message->time_ms, hz, message->sync_score, message->text);
    if (strcmp(want->expected, message->text) == 0 && fabs((double)want->frequency - hz) <= 3) {
        want->found = true;
    }
}

static bool interrupt_ft8_decode(void *context)
{
    unsigned *calls = context;
    return ++*calls == 1u;
}

struct interrupt_after {
    unsigned calls, target;
};

static bool interrupt_after_calls(void *context)
{
    struct interrupt_after *state = context;
    return ++state->calls == state->target;
}

static void test_ft8(const char *filename)
{
    float likelihood[FTX_LDPC_N];
    uint8_t decoded_bits[FTX_LDPC_N];
    int ldpc_errors;
    for (unsigned i = 0; i < FTX_LDPC_N; ++i)
        likelihood[i] = (i * 17u + 7u) % 13u < 6u ? -2.0f : 2.0f;
    ft8_ldpc_decode(likelihood, 15, decoded_bits, &ldpc_errors);
    assert(ldpc_errors > 0);
    struct interrupt_after stop_ldpc = {.target = 3};
    assert(!ft8_ldpc_decode_serviced(likelihood, 15, decoded_bits, &ldpc_errors,
                                     interrupt_after_calls, &stop_ldpc));
    assert(stop_ldpc.calls == 3);

    static struct ft8_rx rx;
    ftx_message_t source = {0};
    assert(ftx_message_encode(&source, NULL, "CQ K1ABC FN42") == FTX_MESSAGE_RC_OK);
    uint8_t tones[79];
    ft8_encode(source.payload, tones);
    assert(!ft8_rx_begin(&rx, 0) && !ft8_rx_begin(&rx, 512));
    assert(ft8_rx_begin(&rx, 192));
    int16_t buffer[257];
    unsigned delay = 4653;
    double carrier = 1234.375, phase = 0;
    uint32_t noise = 1;
    for (unsigned sample = 0; sample < FT8_RX_SLOT_SAMPLES;) {
        size_t count = 0;
        while (count < sizeof(buffer) / sizeof(*buffer) && sample < FT8_RX_SLOT_SAMPLES) {
            unsigned symbol = sample >= delay ? (sample - delay) / FT8_RX_SYMBOL_SAMPLES : 79;
            double signal = 0;
            if (symbol < 79) {
                phase = fmod(phase + (2 * pi / 8000) * (carrier + 6.25 * tones[symbol]), 2 * pi);
                signal = 2600 * sin(phase);
            }
            noise = noise * 1664525 + 1013904223;
            buffer[count++] = (int16_t)(signal + (int32_t)(noise >> 22) - 512);
            ++sample;
        }
        assert(ft8_rx_feed(&rx, buffer, count) == count);
    }
    struct ft8_text want = {.expected = "CQ K1ABC FN42", .frequency = 1234};
    unsigned service_calls = 0, decoded = UINT32_MAX;
    assert(!ft8_rx_decode_serviced(&rx, ft8_message, &want, interrupt_ft8_decode,
                                   &service_calls, &decoded));
    assert(service_calls == 1u && decoded == 0u && !want.found);
    assert(ft8_rx_decode(&rx, ft8_message, &want) > 0 && want.found);
    assert(ft8_rx_feed(&rx, buffer, 1) == 0);
    assert(ft8_rx_begin(&rx, 192));
    assert(ft8_rx_decode(&rx, ft8_message, &want) == 0);

    FILE *file = fopen(filename, "rb");
    assert(file);
    for (;;) {
        uint8_t bytes[2 * sizeof(buffer) / sizeof(*buffer)];
        size_t count = fread(bytes, 2, sizeof(buffer) / sizeof(*buffer), file);
        if (!count) {
            break;
        }
        for (size_t i = 0; i < count; ++i) {
            buffer[i] = (int16_t)(bytes[2 * i] | (unsigned)bytes[2 * i + 1] << 8);
        }
        assert(ft8_rx_feed(&rx, buffer, count) == count);
    }
    assert(feof(file) && !ferror(file));
    fclose(file);
    want = (struct ft8_text){.expected = "GJ0KYZ RK9AX MO05", .frequency = 1234};
    assert(ft8_rx_decode(&rx, ft8_message, &want) > 0 && want.found);
}

#endif

int main(int argc, char **argv)
{
    assert(argc == 2);
    (void)argv;
#if K10_FEATURE_CW || K10_FEATURE_FT8
    test_audio_coefficients();
#endif
#if K10_FEATURE_DOPPLER || K10_FEATURE_FT8 || K10_FEATURE_APRS
    test_gnss();
#endif
#if K10_FEATURE_DOPPLER
    test_doppler();
#endif
#if K10_FEATURE_BK_SPECTRUM || K10_FEATURE_SI4732
    test_spectrum();
#endif
#if K10_FEATURE_CW
    test_cw(650, 8);
    test_cw(700, 20);
    test_cw(550, 35);
#endif
#if K10_FEATURE_FT8
    test_ft8(argv[1]);
#endif
    return 0;
}
