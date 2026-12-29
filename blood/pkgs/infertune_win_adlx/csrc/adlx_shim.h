#ifndef INFERTUNE_ADLX_SHIM_H
#define INFERTUNE_ADLX_SHIM_H

#include <stdint.h>
#include <stddef.h>

// ADLX_RESULT codes (AdlxDefines.h)
#define ADLX_OK 0
#define ADLX_FAIL 3
#define ADLX_INVALID_ARGS 4
#define ADLX_NOT_SUPPORTED 12

typedef int32_t adlx_result;
typedef uint32_t adlx_uint;
typedef int64_t adlx_long;
typedef int32_t adlx_bool;
typedef void* IADLXInterface;
typedef void* IADLXGPU;
typedef void* IADLXGPUList;
typedef void* IADLXManualFanTuning;
typedef void* IADLXManualPowerTuning;
typedef void* IADLXManualGraphicsTuning;
typedef void* IADLXPerformanceMonitoringServices;
typedef void* IADLXGPUTuningServices;
typedef void* IADLXSystem;

typedef struct adlx_int_range {
    int32_t min_value;
    int32_t max_value;
    int32_t step;
} adlx_int_range;

typedef struct adlx_gpu_info {
    const char* vendor_id;
    const char* device_id;
    const char* subsystem_id;
    const char* name;
    const char* driver_path;
    uint32_t total_vram_mb;
    int32_t unique_id;
} adlx_gpu_info;

typedef struct adlx_metrics {
    double edge_c;
    double junction_c;
    double memory_c;
    double power_w;
    int32_t fan_rpm;
    int32_t gfx_mhz;
    int32_t mem_mhz;
    double busy_pct;
    int32_t vram_used_mb;
    int32_t voltage_mv; // -1 if unavailable
} adlx_metrics;

typedef struct adlx_fan_state {
    int32_t temp_c;
    int32_t fan_speed;
} adlx_fan_state;

// Windows API surface (implemented in adlx_shim.c)
adlx_result adlx_shim_get_version(uint64_t* out_version);
adlx_result adlx_shim_enumerate_gpus(IADLXGPUList** out_list);
adlx_result adlx_shim_gpu_list_size(IADLXGPUList* list, adlx_uint* out_size);
adlx_result adlx_shim_gpu_list_at(IADLXGPUList* list, adlx_uint index, IADLXGPU** out_gpu);
adlx_result adlx_shim_gpu_get_info(IADLXGPU* gpu, adlx_gpu_info* out_info);
adlx_result adlx_shim_gpu_release(IADLXGPU* gpu);
adlx_result adlx_shim_gpu_list_release(IADLXGPUList* list);

adlx_result adlx_shim_get_tuning_services(IADLXGPUTuningServices** out_services);
adlx_result adlx_shim_get_perf_services(IADLXPerformanceMonitoringServices** out_services);
adlx_result adlx_shim_tuning_is_supported(IADLXGPUTuningServices* services, IADLXGPU* gpu, int domain, adlx_bool* out_supported);

adlx_result adlx_shim_get_manual_power(IADLXGPUTuningServices* services, IADLXGPU* gpu, IADLXManualPowerTuning** out_tuning);
adlx_result adlx_shim_power_get_range(IADLXManualPowerTuning* tuning, adlx_int_range* out_range);
adlx_result adlx_shim_power_get_limit(IADLXManualPowerTuning* tuning, int32_t* out_pct);
adlx_result adlx_shim_power_set_limit(IADLXManualPowerTuning* tuning, int32_t pct);
adlx_result adlx_shim_power_release(IADLXManualPowerTuning* tuning);

adlx_result adlx_shim_get_manual_gfx(IADLXGPUTuningServices* services, IADLXGPU* gpu, IADLXManualGraphicsTuning** out_tuning);
adlx_result adlx_shim_gfx_get_clock_range(IADLXManualGraphicsTuning* tuning, adlx_int_range* out_range);
adlx_result adlx_shim_gfx_get_clock_offset(IADLXManualGraphicsTuning* tuning, int32_t* out_mhz);
adlx_result adlx_shim_gfx_set_clock_offset(IADLXManualGraphicsTuning* tuning, int32_t mhz);
adlx_result adlx_shim_gfx_get_voltage_range(IADLXManualGraphicsTuning* tuning, adlx_int_range* out_range);
adlx_result adlx_shim_gfx_get_voltage_offset(IADLXManualGraphicsTuning* tuning, int32_t* out_mv);
adlx_result adlx_shim_gfx_set_voltage_offset(IADLXManualGraphicsTuning* tuning, int32_t mv);
adlx_result adlx_shim_gfx_release(IADLXManualGraphicsTuning* tuning);

adlx_result adlx_shim_get_manual_fan(IADLXGPUTuningServices* services, IADLXGPU* gpu, IADLXManualFanTuning** out_tuning);
adlx_result adlx_shim_fan_get_ranges(IADLXManualFanTuning* tuning, adlx_int_range* out_speed, adlx_int_range* out_temp);
adlx_result adlx_shim_fan_get_states(IADLXManualFanTuning* tuning, IADLXGPUList** out_states);
adlx_result adlx_shim_fan_state_list_size(IADLXGPUList* list, adlx_uint* out_size);
adlx_result adlx_shim_fan_state_list_at(IADLXGPUList* list, adlx_uint index, void** out_state);
adlx_result adlx_shim_fan_state_get(void* state, int32_t* out_temp, int32_t* out_speed);
adlx_result adlx_shim_fan_state_set(void* state, int32_t temp, int32_t speed);
adlx_result adlx_shim_fan_set_states(IADLXManualFanTuning* tuning, IADLXGPUList* states);
adlx_result adlx_shim_fan_state_release(void* state);
adlx_result adlx_shim_fan_states_release(IADLXGPUList* list);
adlx_result adlx_shim_fan_release(IADLXManualFanTuning* tuning);

adlx_result adlx_shim_reset_to_factory(IADLXGPUTuningServices* services, IADLXGPU* gpu);

adlx_result adlx_shim_get_metrics(IADLXPerformanceMonitoringServices* services, IADLXGPU* gpu, adlx_metrics* out_metrics);

#endif // INFERTUNE_ADLX_SHIM_H