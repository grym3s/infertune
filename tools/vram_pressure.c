/* Bounded, operator-invoked AMDGPU VRAM pressure for physical acceptance.
 * Build: cc -std=c11 -O2 -Wall -Wextra -Werror tools/vram_pressure.c \
 *          -o vram-pressure $(pkg-config --cflags --libs libdrm_amdgpu)
 * Dry-run validates arguments only; it never examines or opens a DRM node.
 * Allocation success is not guard proof. The physical runner must measure the
 * selected GPU's VRAM delta while this process holds the BO, observe guard
 * engagement, then observe release after the BO is freed.
 */
#define _POSIX_C_SOURCE 200809L
#define _XOPEN_SOURCE 700
#include <amdgpu.h>
#include <amdgpu_drm.h>
#include <dirent.h>
#include <errno.h>
#include <fcntl.h>
#include <inttypes.h>
#include <signal.h>
#include <stdbool.h>
#include <stdint.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <sys/stat.h>
#include <sys/sysmacros.h>
#include <time.h>
#include <unistd.h>

static volatile sig_atomic_t interrupted;

static void stop_handler(int signum) { (void)signum; interrupted = 1; }

static void usage(void) {
    fputs("usage: vram-pressure --pci 0000:c7:00.0 --max-mb N --hold-seconds S [--dry-run]\n"
          "N must be 1..1024; S must be 1..30.\n", stderr);
}

static bool parse_bound(const char *text, unsigned maximum, unsigned *out) {
    char *end = NULL;
    unsigned long value;
    if (!text || !*text || text[0] < '0' || text[0] > '9') return false;
    errno = 0;
    value = strtoul(text, &end, 10);
    if (errno || !end || *end || value < 1 || value > maximum) return false;
    *out = (unsigned)value;
    return true;
}

static bool valid_pci(const char *pci) {
    /* This acceptance helper is deliberately scoped to the selected R9700. */
    return pci && strcmp(pci, "0000:c7:00.0") == 0;
}

static bool read_device_number(const char *node, dev_t *number) {
    char path[256], line[64], tail;
    unsigned major_id, minor_id;
    FILE *stream;
    if (snprintf(path, sizeof(path), "/sys/class/drm/%s/dev", node) >= (int)sizeof(path))
        return false;
    stream = fopen(path, "r");
    if (!stream) return false;
    bool valid = fgets(line, sizeof(line), stream) &&
                 sscanf(line, "%u:%u %c", &major_id, &minor_id, &tail) == 2;
    fclose(stream);
    if (valid) *number = makedev(major_id, minor_id);
    return valid;
}

static bool matching_amdgpu_node(const char *node, const char *pci, dev_t *number) {
    char path[256], resolved[4096];
    const char *base;
    if (snprintf(path, sizeof(path), "/sys/class/drm/%s/device", node) >= (int)sizeof(path) ||
        !realpath(path, resolved)) return false;
    base = strrchr(resolved, '/');
    if (!base || strcmp(base + 1, pci)) return false;
    if (snprintf(path, sizeof(path), "/sys/class/drm/%s/device/driver", node) >= (int)sizeof(path) ||
        !realpath(path, resolved)) return false;
    base = strrchr(resolved, '/');
    if (!base || strcmp(base + 1, "amdgpu")) return false;
    return read_device_number(node, number);
}

static int find_unique_render_node(const char *pci, char *path, size_t size, dev_t *number) {
    DIR *directory = opendir("/sys/class/drm");
    struct dirent *entry;
    int matches = 0;
    if (!directory) { perror("open /sys/class/drm"); return -1; }
    while ((entry = readdir(directory))) {
        const char *name = entry->d_name;
        if (strncmp(name, "renderD", 7)) continue;
        const char *digits = name + 7;
        if (!*digits) continue;
        while (*digits >= '0' && *digits <= '9') ++digits;
        if (*digits) continue;
        dev_t candidate;
        if (!matching_amdgpu_node(name, pci, &candidate)) continue;
        ++matches;
        if (matches == 1) {
            if (snprintf(path, size, "/dev/dri/%s", name) >= (int)size) {
                closedir(directory);
                return -1;
            }
            *number = candidate;
        }
    }
    closedir(directory);
    if (matches != 1) {
        fprintf(stderr, "refusing PCI %s: expected one AMDGPU render node, found %d\n", pci, matches);
        return -1;
    }
    return 0;
}

int main(int argc, char **argv) {
    const char *pci = NULL;
    unsigned max_mb = 0, hold_seconds = 0;
    bool dry_run = false;
    for (int i = 1; i < argc; ++i) {
        if (!strcmp(argv[i], "--pci") && !pci && i + 1 < argc) pci = argv[++i];
        else if (!strcmp(argv[i], "--max-mb") && !max_mb && i + 1 < argc) {
            if (!parse_bound(argv[++i], 1024, &max_mb)) { usage(); return 2; }
        } else if (!strcmp(argv[i], "--hold-seconds") && !hold_seconds && i + 1 < argc) {
            if (!parse_bound(argv[++i], 30, &hold_seconds)) { usage(); return 2; }
        } else if (!strcmp(argv[i], "--dry-run") && !dry_run) dry_run = true;
        else { usage(); return 2; }
    }
    if (!valid_pci(pci) || !max_mb || !hold_seconds) { usage(); return 2; }
    if (dry_run) {
        printf("dry-run: PCI %s, VRAM allocation %u MiB, hold %u seconds; no device opened\n",
               pci, max_mb, hold_seconds);
        return 0;
    }

    char node[128];
    dev_t expected;
    if (find_unique_render_node(pci, node, sizeof(node), &expected)) return 1;
    int fd = open(node, O_RDWR | O_CLOEXEC | O_NOFOLLOW);
    if (fd < 0) { perror("open selected render node"); return 1; }
    struct stat st;
    if (fstat(fd, &st) || !S_ISCHR(st.st_mode) || st.st_rdev != expected) {
        fputs("selected render node identity changed; refusing\n", stderr);
        close(fd);
        return 1;
    }

    uint32_t major_version, minor_version;
    amdgpu_device_handle device = NULL;
    int rc = amdgpu_device_initialize(fd, &major_version, &minor_version, &device);
    if (rc) {
        fprintf(stderr, "amdgpu_device_initialize failed: %d\n", rc);
        close(fd);
        return 1;
    }

    uint64_t bytes = (uint64_t)max_mb * 1024 * 1024;
    struct amdgpu_bo_alloc_request request = {
        .alloc_size = bytes, .phys_alignment = 4096,
        .preferred_heap = AMDGPU_GEM_DOMAIN_VRAM,
        .flags = AMDGPU_GEM_CREATE_CPU_ACCESS_REQUIRED,
    };
    amdgpu_bo_handle buffer = NULL;
    void *mapped = NULL;
    rc = amdgpu_bo_alloc(device, &request, &buffer);
    if (rc) { fprintf(stderr, "VRAM allocation failed: %d\n", rc); goto cleanup; }
    rc = amdgpu_bo_cpu_map(buffer, &mapped);
    if (rc) { fprintf(stderr, "VRAM CPU map failed: %d\n", rc); goto cleanup; }

    struct sigaction action = { .sa_handler = stop_handler };
    sigemptyset(&action.sa_mask);
    sigaction(SIGTERM, &action, NULL);
    sigaction(SIGINT, &action, NULL);
    volatile unsigned char *touch = mapped;
    long page_size = sysconf(_SC_PAGESIZE);
    if (page_size <= 0) page_size = 4096;
    uint64_t touched_pages = 0;
    for (uint64_t offset = 0; offset < bytes && !interrupted; offset += (uint64_t)page_size) {
        touch[offset] = 1;
        ++touched_pages;
    }
    if (!interrupted) touch[bytes - 1] = 1;
    printf("PCI %s node %s: allocated %" PRIu64 " bytes VRAM; touched %" PRIu64
           " pages; hold %u seconds\n", pci, node, bytes, touched_pages, hold_seconds);
    fflush(stdout);
    if (!interrupted) {
        struct timespec until, now;
        if (clock_gettime(CLOCK_MONOTONIC, &now)) { perror("clock_gettime"); rc = -1; goto cleanup; }
        until = now;
        until.tv_sec += hold_seconds;
        while (!interrupted) {
            if (clock_gettime(CLOCK_MONOTONIC, &now)) { perror("clock_gettime"); rc = -1; break; }
            if (now.tv_sec > until.tv_sec ||
                (now.tv_sec == until.tv_sec && now.tv_nsec >= until.tv_nsec)) break;
            struct timespec remaining = {
                .tv_sec = until.tv_sec - now.tv_sec,
                .tv_nsec = until.tv_nsec - now.tv_nsec,
            };
            if (remaining.tv_nsec < 0) { --remaining.tv_sec; remaining.tv_nsec += 1000000000L; }
            nanosleep(&remaining, NULL);
        }
    }

cleanup:
    if (mapped) amdgpu_bo_cpu_unmap(buffer);
    if (buffer) amdgpu_bo_free(buffer);
    amdgpu_device_deinitialize(device);
    close(fd);
    if (interrupted) {
        fputs("interrupted; VRAM allocation released\n", stderr);
        rc = -1;
    }
    return rc ? 1 : 0;
}
