#include "adlx_shim.h"

#ifdef _WIN32
#include <windows.h>

// Internal COM vtable structures mirroring ADLX C++ interfaces
typedef struct IADLXInterfaceVtbl {
    adlx_long (*Acquire)(IADLXInterface* self);
    adlx_long (*Release)(IADLXInterface* self);
    adlx_result (*QueryInterface)(IADLXInterface* self, const char* iid, void** out);
} IADLXInterfaceVtbl;

typedef struct IADLXSystemVtbl {
    adlx_long (*Acquire)(IADLXInterface* self);
    adlx_long (*Release)(IADLXInterface* self);
    adlx_result (*QueryInterface)(IADLXInterface* self, const char* iid, void** out);
    adlx_result (*GetHybridGraphicsType)(IADLXSystem* self, int32_t* out);
    adlx_result (*GetGPUs)(IADLXSystem* self, IADLXGPUList** out);
    adlx_result (*QueryFullVersion)(IADLXSystem* self, uint64_t* out);
    adlx_result (*GetPerformanceMonitoringServices)(IADLXSystem* self, IADLXPerformanceMonitoringServices** out);
    adlx_result (*GetGPUTuningServices)(IADLXSystem* self, IADLXGPUTuningServices** out);
} IADLXSystemVtbl;

typedef struct IADLXGPUListVtbl {
    adlx_long (*Acquire)(IADLXInterface* self);
    adlx_long (*Release)(IADLXInterface* self);
    adlx_result (*QueryInterface)(IADLXInterface* self, const char* iid, void** out);
    adlx_uint (*Size)(IADLXGPUList* self);
    int32_t (*Empty)(IADLXGPUList* self);
    adlx_result (*At)(IADLXGPUList* self, adlx_uint index, IADLXGPU** out);
} IADLXGPUListVtbl;

typedef struct IADLXGPUVtbl {
    adlx_long (*Acquire)(IADLXInterface* self);
    adlx_long (*Release)(IADLXInterface* self);
    adlx_result (*QueryInterface)(IADLXInterface* self, const char* iid, void** out);
    adlx_result (*VendorId)(IADLXGPU* self, const char** out);
    adlx_result (*DeviceId)(IADLXGPU* self, const char** out);
    adlx_result (*SubSystemId)(IADLXGPU* self, const char** out);
    adlx_result (*Name)(IADLXGPU* self, const char** out);
    adlx_result (*DriverPath)(IADLXGPU* self, const char** out);
    adlx_result (*TotalVRAM)(IADLXGPU* self, uint32_t* out);
    adlx_result (*UniqueId)(IADLXGPU* self, int32_t* out);
} IADLXGPUVtbl;

typedef struct IADLXGPUTuningServicesVtbl {
    adlx_long (*Acquire)(IADLXInterface* self);
    adlx_long (*Release)(IADLXInterface* self);
    adlx_result (*QueryInterface)(IADLXInterface* self, const char* iid, void** out);
    adlx_result (*IsSupportedManualFanTuning)(IADLXGPUTuningServices* self, IADLXGPU* gpu, adlx_bool* out);
    adlx_result (*GetManualFanTuning)(IADLXGPUTuningServices* self, IADLXGPU* gpu, IADLXManualFanTuning** out);
    adlx_result (*IsSupportedManualPowerTuning)(IADLXGPUTuningServices* self, IADLXGPU* gpu, adlx_bool* out);
    adlx_result (*GetManualPowerTuning)(IADLXGPUTuningServices* self, IADLXGPU* gpu, IADLXManualPowerTuning** out);
    adlx_result (*IsSupportedManualGFXTuning)(IADLXGPUTuningServices* self, IADLXGPU* gpu, adlx_bool* out);
    adlx_result (*GetManualGFXTuning)(IADLXGPUTuningServices* self, IADLXGPU* gpu, IADLXManualGraphicsTuning** out);
    adlx_result (*ResetToFactory)(IADLXGPUTuningServices* self, IADLXGPU* gpu);
} IADLXGPUTuningServicesVtbl;

typedef struct IADLXManualPowerTuningVtbl {
    adlx_long (*Acquire)(IADLXInterface* self);
    adlx_long (*Release)(IADLXInterface* self);
    adlx_result (*QueryInterface)(IADLXInterface* self, const char* iid, void** out);
    adlx_result (*GetTuningRange)(IADLXManualPowerTuning* self, adlx_int_range* out);
    adlx_result (*GetPowerLimit)(IADLXManualPowerTuning* self, int32_t* out);
    adlx_result (*SetPowerLimit)(IADLXManualPowerTuning* self, int32_t pct);
} IADLXManualPowerTuningVtbl;

typedef struct IADLXManualGraphicsTuningVtbl {
    adlx_long (*Acquire)(IADLXInterface* self);
    adlx_long (*Release)(IADLXInterface* self);
    adlx_result (*QueryInterface)(IADLXInterface* self, const char* iid, void** out);
    adlx_result (*GetGFXClockRange)(IADLXManualGraphicsTuning* self, adlx_int_range* out);
    adlx_result (*GetGFXClockOffset)(IADLXManualGraphicsTuning* self, int32_t* out);
    adlx_result (*SetGFXClockOffset)(IADLXManualGraphicsTuning* self, int32_t mhz);
    adlx_result (*GetGFXVoltageRange)(IADLXManualGraphicsTuning* self, adlx_int_range* out);
    adlx_result (*GetGFXVoltageOffset)(IADLXManualGraphicsTuning* self, int32_t* out);
    adlx_result (*SetGFXVoltageOffset)(IADLXManualGraphicsTuning* self, int32_t mv);
} IADLXManualGraphicsTuningVtbl;

typedef struct IADLXManualFanTuningVtbl {
    adlx_long (*Acquire)(IADLXInterface* self);
    adlx_long (*Release)(IADLXInterface* self);
    adlx_result (*QueryInterface)(IADLXInterface* self, const char* iid, void** out);
    adlx_result (*GetFanTuningRanges)(IADLXManualFanTuning* self, adlx_int_range* out_speed, adlx_int_range* out_temp);
    adlx_result (*GetFanTuningStates)(IADLXManualFanTuning* self, IADLXGPUList** out);
    adlx_result (*GetEmptyFanTuningStates)(IADLXManualFanTuning* self, IADLXGPUList** out);
    adlx_result (*SetFanTuningStates)(IADLXManualFanTuning* self, IADLXGPUList* states);
} IADLXManualFanTuningVtbl;

typedef struct IADLXFanTuningStateListVtbl {
    adlx_long (*Acquire)(IADLXInterface* self);
    adlx_long (*Release)(IADLXInterface* self);
    adlx_result (*QueryInterface)(IADLXInterface* self, const char* iid, void** out);
    adlx_uint (*Size)(IADLXGPUList* self);
    int32_t (*Empty)(IADLXGPUList* self);
    adlx_result (*At)(IADLXGPUList* self, adlx_uint index, void** out);
} IADLXFanTuningStateListVtbl;

typedef struct IADLXFanTuningStateVtbl {
    adlx_long (*Acquire)(IADLXInterface* self);
    adlx_long (*Release)(IADLXInterface* self);
    adlx_result (*QueryInterface)(IADLXInterface* self, const char* iid, void** out);
    adlx_result (*GetFanSpeed)(void* self, int32_t* out);
    adlx_result (*SetFanSpeed)(void* self, int32_t speed);
    adlx_result (*GetTemperature)(void* self, int32_t* out);
    adlx_result (*SetTemperature)(void* self, int32_t temp);
} IADLXFanTuningStateVtbl;

typedef struct IADLXPerformanceMonitoringServicesVtbl {
    adlx_long (*Acquire)(IADLXInterface* self);
    adlx_long (*Release)(IADLXInterface* self);
    adlx_result (*QueryInterface)(IADLXInterface* self, const char* iid, void** out);
    adlx_result (*GetCurrentGPUMetrics)(IADLXPerformanceMonitoringServices* self, IADLXGPU* gpu, adlx_metrics* out);
} IADLXPerformanceMonitoringServicesVtbl;

// Global state for lazy DLL loading
static HMODULE g_adlx_dll = NULL;
static IADLXSystem* g_adlx_system = NULL;
static IADLXGPUTuningServices* g_adlx_tuning = NULL;
static IADLXPerformanceMonitoringServices* g_adlx_perf = NULL;

typedef adlx_result (*ADLXInitialize_fn)(uint64_t, IADLXSystem**);
typedef adlx_result (*ADLXTerminate_fn)(void);

static adlx_result ensure_initialized(void) {
    if (g_adlx_system != NULL) {
        return ADLX_OK;
    }
    if (g_adlx_dll == NULL) {
        g_adlx_dll = LoadLibraryA("amdadlx64.dll");
        if (g_adlx_dll == NULL) {
            return ADLX_NOT_SUPPORTED;
        }
        ADLXInitialize_fn init_fn = (ADLXInitialize_fn)GetProcAddress(g_adlx_dll, "ADLXInitialize");
        if (init_fn == NULL) {
            return ADLX_FAIL;
        }
        adlx_result res = init_fn((1ULL << 48), &g_adlx_system);
        if (res != ADLX_OK) {
            return res;
        }
        IADLXSystemVtbl* sys_vtbl = *(IADLXSystemVtbl**)g_adlx_system;
        if (sys_vtbl->GetGPUTuningServices != NULL) {
            g_adlx_tuning = NULL;
            sys_vtbl->GetGPUTuningServices(g_adlx_system, &g_adlx_tuning);
        }
        if (sys_vtbl->GetPerformanceMonitoringServices != NULL) {
            g_adlx_perf = NULL;
            sys_vtbl->GetPerformanceMonitoringServices(g_adlx_system, &g_adlx_perf);
        }
    }
    return ADLX_OK;
}

adlx_result adlx_shim_get_version(uint64_t* out_version) {
    adlx_result res = ensure_initialized();
    if (res != ADLX_OK) return res;
    IADLXSystemVtbl* vtbl = *(IADLXSystemVtbl**)g_adlx_system;
    return vtbl->QueryFullVersion(g_adlx_system, out_version);
}

adlx_result adlx_shim_enumerate_gpus(IADLXGPUList** out_list) {
    adlx_result res = ensure_initialized();
    if (res != ADLX_OK) return res;
    IADLXSystemVtbl* vtbl = *(IADLXSystemVtbl**)g_adlx_system;
    return vtbl->GetGPUs(g_adlx_system, out_list);
}

adlx_result adlx_shim_gpu_list_size(IADLXGPUList* list, adlx_uint* out_size) {
    IADLXGPUListVtbl* vtbl = *(IADLXGPUListVtbl**)list;
    *out_size = vtbl->Size(list);
    return ADLX_OK;
}

adlx_result adlx_shim_gpu_list_at(IADLXGPUList* list, adlx_uint index, IADLXGPU** out_gpu) {
    IADLXGPUListVtbl* vtbl = *(IADLXGPUListVtbl**)list;
    return vtbl->At(list, index, out_gpu);
}

adlx_result adlx_shim_gpu_get_info(IADLXGPU* gpu, adlx_gpu_info* out_info) {
    IADLXGPUVtbl* vtbl = *(IADLXGPUVtbl**)gpu;
    const char* vendor = NULL;
    const char* device = NULL;
    const char* subsystem = NULL;
    const char* name = NULL;
    const char* driver = NULL;
    uint32_t vram = 0;
    int32_t unique = 0;

    adlx_result res = vtbl->VendorId(gpu, &vendor);
    if (res != ADLX_OK) return res;
    res = vtbl->DeviceId(gpu, &device);
    if (res != ADLX_OK) return res;
    vtbl->SubSystemId(gpu, &subsystem); // Optional
    res = vtbl->Name(gpu, &name);
    if (res != ADLX_OK) return res;
    vtbl->DriverPath(gpu, &driver); // Optional
    res = vtbl->TotalVRAM(gpu, &vram);
    if (res != ADLX_OK) return res;
    res = vtbl->UniqueId(gpu, &unique);
    if (res != ADLX_OK) return res;

    out_info->vendor_id = vendor;
    out_info->device_id = device;
    out_info->subsystem_id = subsystem;
    out_info->name = name;
    out_info->driver_path = driver;
    out_info->total_vram_mb = vram;
    out_info->unique_id = unique;
    return ADLX_OK;
}

adlx_result adlx_shim_gpu_release(IADLXGPU* gpu) {
    IADLXGPUVtbl* vtbl = *(IADLXGPUVtbl**)gpu;
    return (adlx_result)vtbl->Release(gpu);
}

adlx_result adlx_shim_gpu_list_release(IADLXGPUList* list) {
    IADLXGPUListVtbl* vtbl = *(IADLXGPUListVtbl**)list;
    return (adlx_result)vtbl->Release(list);
}

adlx_result adlx_shim_get_tuning_services(IADLXGPUTuningServices** out_services) {
    adlx_result res = ensure_initialized();
    if (res != ADLX_OK) return res;
    *out_services = g_adlx_tuning;
    return (g_adlx_tuning != NULL) ? ADLX_OK : ADLX_NOT_SUPPORTED;
}

adlx_result adlx_shim_get_perf_services(IADLXPerformanceMonitoringServices** out_services) {
    adlx_result res = ensure_initialized();
    if (res != ADLX_OK) return res;
    *out_services = g_adlx_perf;
    return (g_adlx_perf != NULL) ? ADLX_OK : ADLX_NOT_SUPPORTED;
}

adlx_result adlx_shim_tuning_is_supported(IADLXGPUTuningServices* services, IADLXGPU* gpu, int domain, adlx_bool* out_supported) {
    IADLXGPUTuningServicesVtbl* vtbl = *(IADLXGPUTuningServicesVtbl**)services;
    if (domain == 0) return vtbl->IsSupportedManualFanTuning(services, gpu, out_supported);
    if (domain == 1) return vtbl->IsSupportedManualPowerTuning(services, gpu, out_supported);
    if (domain == 2) return vtbl->IsSupportedManualGFXTuning(services, gpu, out_supported);
    return ADLX_INVALID_ARGS;
}

adlx_result adlx_shim_get_manual_power(IADLXGPUTuningServices* services, IADLXGPU* gpu, IADLXManualPowerTuning** out_tuning) {
    IADLXGPUTuningServicesVtbl* vtbl = *(IADLXGPUTuningServicesVtbl**)services;
    return vtbl->GetManualPowerTuning(services, gpu, out_tuning);
}

adlx_result adlx_shim_power_get_range(IADLXManualPowerTuning* tuning, adlx_int_range* out_range) {
    IADLXManualPowerTuningVtbl* vtbl = *(IADLXManualPowerTuningVtbl**)tuning;
    return vtbl->GetTuningRange(tuning, out_range);
}

adlx_result adlx_shim_power_get_limit(IADLXManualPowerTuning* tuning, int32_t* out_pct) {
    IADLXManualPowerTuningVtbl* vtbl = *(IADLXManualPowerTuningVtbl**)tuning;
    return vtbl->GetPowerLimit(tuning, out_pct);
}

adlx_result adlx_shim_power_set_limit(IADLXManualPowerTuning* tuning, int32_t pct) {
    IADLXManualPowerTuningVtbl* vtbl = *(IADLXManualPowerTuningVtbl**)tuning;
    return vtbl->SetPowerLimit(tuning, pct);
}

adlx_result adlx_shim_power_release(IADLXManualPowerTuning* tuning) {
    IADLXManualPowerTuningVtbl* vtbl = *(IADLXManualPowerTuningVtbl**)tuning;
    return (adlx_result)vtbl->Release(tuning);
}

adlx_result adlx_shim_get_manual_gfx(IADLXGPUTuningServices* services, IADLXGPU* gpu, IADLXManualGraphicsTuning** out_tuning) {
    IADLXGPUTuningServicesVtbl* vtbl = *(IADLXGPUTuningServicesVtbl**)services;
    return vtbl->GetManualGFXTuning(services, gpu, out_tuning);
}

adlx_result adlx_shim_gfx_get_clock_range(IADLXManualGraphicsTuning* tuning, adlx_int_range* out_range) {
    IADLXManualGraphicsTuningVtbl* vtbl = *(IADLXManualGraphicsTuningVtbl**)tuning;
    return vtbl->GetGFXClockRange(tuning, out_range);
}

adlx_result adlx_shim_gfx_get_clock_offset(IADLXManualGraphicsTuning* tuning, int32_t* out_mhz) {
    IADLXManualGraphicsTuningVtbl* vtbl = *(IADLXManualGraphicsTuningVtbl**)tuning;
    return vtbl->GetGFXClockOffset(tuning, out_mhz);
}

adlx_result adlx_shim_gfx_set_clock_offset(IADLXManualGraphicsTuning* tuning, int32_t mhz) {
    IADLXManualGraphicsTuningVtbl* vtbl = *(IADLXManualGraphicsTuningVtbl**)tuning;
    return vtbl->SetGFXClockOffset(tuning, mhz);
}

adlx_result adlx_shim_gfx_get_voltage_range(IADLXManualGraphicsTuning* tuning, adlx_int_range* out_range) {
    IADLXManualGraphicsTuningVtbl* vtbl = *(IADLXManualGraphicsTuningVtbl**)tuning;
    return vtbl->GetGFXVoltageRange(tuning, out_range);
}

adlx_result adlx_shim_gfx_get_voltage_offset(IADLXManualGraphicsTuning* tuning, int32_t* out_mv) {
    IADLXManualGraphicsTuningVtbl* vtbl = *(IADLXManualGraphicsTuningVtbl**)tuning;
    return vtbl->GetGFXVoltageOffset(tuning, out_mv);
}

adlx_result adlx_shim_gfx_set_voltage_offset(IADLXManualGraphicsTuning* tuning, int32_t mv) {
    IADLXManualGraphicsTuningVtbl* vtbl = *(IADLXManualGraphicsTuningVtbl**)tuning;
    return vtbl->SetGFXVoltageOffset(tuning, mv);
}

adlx_result adlx_shim_gfx_release(IADLXManualGraphicsTuning* tuning) {
    IADLXManualGraphicsTuningVtbl* vtbl = *(IADLXManualGraphicsTuningVtbl**)tuning;
    return (adlx_result)vtbl->Release(tuning);
}

adlx_result adlx_shim_get_manual_fan(IADLXGPUTuningServices* services, IADLXGPU* gpu, IADLXManualFanTuning** out_tuning) {
    IADLXGPUTuningServicesVtbl* vtbl = *(IADLXGPUTuningServicesVtbl**)services;
    return vtbl->GetManualFanTuning(services, gpu, out_tuning);
}

adlx_result adlx_shim_fan_get_ranges(IADLXManualFanTuning* tuning, adlx_int_range* out_speed, adlx_int_range* out_temp) {
    IADLXManualFanTuningVtbl* vtbl = *(IADLXManualFanTuningVtbl**)tuning;
    return vtbl->GetFanTuningRanges(tuning, out_speed, out_temp);
}

adlx_result adlx_shim_fan_get_states(IADLXManualFanTuning* tuning, IADLXGPUList** out_states) {
    IADLXManualFanTuningVtbl* vtbl = *(IADLXManualFanTuningVtbl**)tuning;
    return vtbl->GetFanTuningStates(tuning, out_states);
}

adlx_result adlx_shim_fan_state_list_size(IADLXGPUList* list, adlx_uint* out_size) {
    IADLXFanTuningStateListVtbl* vtbl = *(IADLXFanTuningStateListVtbl**)list;
    *out_size = vtbl->Size(list);
    return ADLX_OK;
}

adlx_result adlx_shim_fan_state_list_at(IADLXGPUList* list, adlx_uint index, void** out_state) {
    IADLXFanTuningStateListVtbl* vtbl = *(IADLXFanTuningStateListVtbl**)list;
    return vtbl->At(list, index, out_state);
}

adlx_result adlx_shim_fan_state_get(void* state, int32_t* out_temp, int32_t* out_speed) {
    IADLXFanTuningStateVtbl* vtbl = *(IADLXFanTuningStateVtbl**)state;
    adlx_result res = vtbl->GetTemperature(state, out_temp);
    if (res != ADLX_OK) return res;
    return vtbl->GetFanSpeed(state, out_speed);
}

adlx_result adlx_shim_fan_state_set(void* state, int32_t temp, int32_t speed) {
    IADLXFanTuningStateVtbl* vtbl = *(IADLXFanTuningStateVtbl**)state;
    adlx_result res = vtbl->SetTemperature(state, temp);
    if (res != ADLX_OK) return res;
    return vtbl->SetFanSpeed(state, speed);
}

adlx_result adlx_shim_fan_set_states(IADLXManualFanTuning* tuning, IADLXGPUList* states) {
    IADLXManualFanTuningVtbl* vtbl = *(IADLXManualFanTuningVtbl**)tuning;
    return vtbl->SetFanTuningStates(tuning, states);
}

adlx_result adlx_shim_fan_state_release(void* state) {
    IADLXFanTuningStateVtbl* vtbl = *(IADLXFanTuningStateVtbl**)state;
    return (adlx_result)vtbl->Release(state);
}

adlx_result adlx_shim_fan_states_release(IADLXGPUList* list) {
    IADLXFanTuningStateListVtbl* vtbl = *(IADLXFanTuningStateListVtbl**)list;
    return (adlx_result)vtbl->Release(list);
}

adlx_result adlx_shim_fan_release(IADLXManualFanTuning* tuning) {
    IADLXManualFanTuningVtbl* vtbl = *(IADLXManualFanTuningVtbl**)tuning;
    return (adlx_result)vtbl->Release(tuning);
}

adlx_result adlx_shim_reset_to_factory(IADLXGPUTuningServices* services, IADLXGPU* gpu) {
    IADLXGPUTuningServicesVtbl* vtbl = *(IADLXGPUTuningServicesVtbl**)services;
    return vtbl->ResetToFactory(services, gpu);
}

adlx_result adlx_shim_get_metrics(IADLXPerformanceMonitoringServices* services, IADLXGPU* gpu, adlx_metrics* out_metrics) {
    IADLXPerformanceMonitoringServicesVtbl* vtbl = *(IADLXPerformanceMonitoringServicesVtbl**)services;
    return vtbl->GetCurrentGPUMetrics(services, gpu, out_metrics);
}

#else // !_WIN32

// Clean non-Windows compile guard returning ADLX_NOT_SUPPORTED
adlx_result adlx_shim_get_version(uint64_t* out_version) { *out_version = 0; return ADLX_NOT_SUPPORTED; }
adlx_result adlx_shim_enumerate_gpus(IADLXGPUList** out_list) { *out_list = NULL; return ADLX_NOT_SUPPORTED; }
adlx_result adlx_shim_gpu_list_size(IADLXGPUList* list, adlx_uint* out_size) { (void)list; *out_size = 0; return ADLX_NOT_SUPPORTED; }
adlx_result adlx_shim_gpu_list_at(IADLXGPUList* list, adlx_uint index, IADLXGPU** out_gpu) { (void)list; (void)index; *out_gpu = NULL; return ADLX_NOT_SUPPORTED; }
adlx_result adlx_shim_gpu_get_info(IADLXGPU* gpu, adlx_gpu_info* out_info) { (void)gpu; (void)out_info; return ADLX_NOT_SUPPORTED; }
adlx_result adlx_shim_gpu_release(IADLXGPU* gpu) { (void)gpu; return ADLX_NOT_SUPPORTED; }
adlx_result adlx_shim_gpu_list_release(IADLXGPUList* list) { (void)list; return ADLX_NOT_SUPPORTED; }
adlx_result adlx_shim_get_tuning_services(IADLXGPUTuningServices** out_services) { *out_services = NULL; return ADLX_NOT_SUPPORTED; }
adlx_result adlx_shim_get_perf_services(IADLXPerformanceMonitoringServices** out_services) { *out_services = NULL; return ADLX_NOT_SUPPORTED; }
adlx_result adlx_shim_tuning_is_supported(IADLXGPUTuningServices* services, IADLXGPU* gpu, int domain, adlx_bool* out_supported) { (void)services; (void)gpu; (void)domain; *out_supported = 0; return ADLX_NOT_SUPPORTED; }
adlx_result adlx_shim_get_manual_power(IADLXGPUTuningServices* services, IADLXGPU* gpu, IADLXManualPowerTuning** out_tuning) { (void)services; (void)gpu; *out_tuning = NULL; return ADLX_NOT_SUPPORTED; }
adlx_result adlx_shim_power_get_range(IADLXManualPowerTuning* tuning, adlx_int_range* out_range) { (void)tuning; (void)out_range; return ADLX_NOT_SUPPORTED; }
adlx_result adlx_shim_power_get_limit(IADLXManualPowerTuning* tuning, int32_t* out_pct) { (void)tuning; *out_pct = 0; return ADLX_NOT_SUPPORTED; }
adlx_result adlx_shim_power_set_limit(IADLXManualPowerTuning* tuning, int32_t pct) { (void)tuning; (void)pct; return ADLX_NOT_SUPPORTED; }
adlx_result adlx_shim_power_release(IADLXManualPowerTuning* tuning) { (void)tuning; return ADLX_NOT_SUPPORTED; }
adlx_result adlx_shim_get_manual_gfx(IADLXGPUTuningServices* services, IADLXGPU* gpu, IADLXManualGraphicsTuning** out_tuning) { (void)services; (void)gpu; *out_tuning = NULL; return ADLX_NOT_SUPPORTED; }
adlx_result adlx_shim_gfx_get_clock_range(IADLXManualGraphicsTuning* tuning, adlx_int_range* out_range) { (void)tuning; (void)out_range; return ADLX_NOT_SUPPORTED; }
adlx_result adlx_shim_gfx_get_clock_offset(IADLXManualGraphicsTuning* tuning, int32_t* out_mhz) { (void)tuning; *out_mhz = 0; return ADLX_NOT_SUPPORTED; }
adlx_result adlx_shim_gfx_set_clock_offset(IADLXManualGraphicsTuning* tuning, int32_t mhz) { (void)tuning; (void)mhz; return ADLX_NOT_SUPPORTED; }
adlx_result adlx_shim_gfx_get_voltage_range(IADLXManualGraphicsTuning* tuning, adlx_int_range* out_range) { (void)tuning; (void)out_range; return ADLX_NOT_SUPPORTED; }
adlx_result adlx_shim_gfx_get_voltage_offset(IADLXManualGraphicsTuning* tuning, int32_t* out_mv) { (void)tuning; *out_mv = 0; return ADLX_NOT_SUPPORTED; }
adlx_result adlx_shim_gfx_set_voltage_offset(IADLXManualGraphicsTuning* tuning, int32_t mv) { (void)tuning; (void)mv; return ADLX_NOT_SUPPORTED; }
adlx_result adlx_shim_gfx_release(IADLXManualGraphicsTuning* tuning) { (void)tuning; return ADLX_NOT_SUPPORTED; }
adlx_result adlx_shim_get_manual_fan(IADLXGPUTuningServices* services, IADLXGPU* gpu, IADLXManualFanTuning** out_tuning) { (void)services; (void)gpu; *out_tuning = NULL; return ADLX_NOT_SUPPORTED; }
adlx_result adlx_shim_fan_get_ranges(IADLXManualFanTuning* tuning, adlx_int_range* out_speed, adlx_int_range* out_temp) { (void)tuning; (void)out_speed; (void)out_temp; return ADLX_NOT_SUPPORTED; }
adlx_result adlx_shim_fan_get_states(IADLXManualFanTuning* tuning, IADLXGPUList** out_states) { (void)tuning; *out_states = NULL; return ADLX_NOT_SUPPORTED; }
adlx_result adlx_shim_fan_state_list_size(IADLXGPUList* list, adlx_uint* out_size) { (void)list; *out_size = 0; return ADLX_NOT_SUPPORTED; }
adlx_result adlx_shim_fan_state_list_at(IADLXGPUList* list, adlx_uint index, void** out_state) { (void)list; (void)index; *out_state = NULL; return ADLX_NOT_SUPPORTED; }
adlx_result adlx_shim_fan_state_get(void* state, int32_t* out_temp, int32_t* out_speed) { (void)state; *out_temp = 0; *out_speed = 0; return ADLX_NOT_SUPPORTED; }
adlx_result adlx_shim_fan_state_set(void* state, int32_t temp, int32_t speed) { (void)state; (void)temp; (void)speed; return ADLX_NOT_SUPPORTED; }
adlx_result adlx_shim_fan_set_states(IADLXManualFanTuning* tuning, IADLXGPUList* states) { (void)tuning; (void)states; return ADLX_NOT_SUPPORTED; }
adlx_result adlx_shim_fan_state_release(void* state) { (void)state; return ADLX_NOT_SUPPORTED; }
adlx_result adlx_shim_fan_states_release(IADLXGPUList* list) { (void)list; return ADLX_NOT_SUPPORTED; }
adlx_result adlx_shim_fan_release(IADLXManualFanTuning* tuning) { (void)tuning; return ADLX_NOT_SUPPORTED; }
adlx_result adlx_shim_reset_to_factory(IADLXGPUTuningServices* services, IADLXGPU* gpu) { (void)services; (void)gpu; return ADLX_NOT_SUPPORTED; }
adlx_result adlx_shim_get_metrics(IADLXPerformanceMonitoringServices* services, IADLXGPU* gpu, adlx_metrics* out_metrics) { (void)services; (void)gpu; (void)out_metrics; return ADLX_NOT_SUPPORTED; }

#endif // _WIN32