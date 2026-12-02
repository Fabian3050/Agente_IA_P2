<template>
  <div class="h-full overflow-y-auto space-y-6">
    <SectionHeader
      title="Configuración del Sistema"
      description="Parámetros del agente IA, microservicios, conexiones con DSpace-CRIS y fuentes externas."
    />

    <!-- Microservices Health Status -->
    <Card customClass="p-5">
      <div class="flex items-center justify-between mb-4">
        <div>
          <h3 class="text-sm font-semibold text-[#1a2332]">Estado de Microservicios</h3>
        </div>
        <button
          @click="checkServices"
          class="flex items-center gap-1.5 px-3 py-1.5 text-xs text-[#00aea7] border border-[#00aea7]/30 rounded-lg hover:bg-[#00aea7]/5 cursor-pointer font-medium"
        >
          <RefreshCw :size="13" :class="{ 'animate-spin': checking }" />
          <span>Verificar Servicios</span>
        </button>
      </div>

      <div class="grid grid-cols-1 md:grid-cols-2 lg:grid-cols-4 gap-3">
        <div
          v-for="s in services"
          :key="s.service"
          class="p-3 rounded-xl border border-gray-100 bg-gray-50 flex items-center justify-between"
        >
          <div>
            <p class="text-xs font-semibold text-gray-800">{{ s.name }}</p>
            <p class="text-[10px] text-gray-500 font-mono mt-0.5">Puerto: {{ s.port }}</p>
          </div>
          <span
            :class="[
              'inline-flex items-center gap-1 px-2.5 py-1 rounded-full text-[11px] font-semibold',
              s.status === 'online' ? 'bg-emerald-50 text-emerald-700 border border-emerald-200' : 'bg-red-50 text-red-700 border border-red-200'
            ]"
          >
            <span :class="['w-1.5 h-1.5 rounded-full', s.status === 'online' ? 'bg-emerald-500' : 'bg-red-500']"></span>
            {{ s.status === 'online' ? 'Online' : 'Offline' }}
          </span>
        </div>
      </div>
    </Card>

    <div class="grid grid-cols-1 xl:grid-cols-2 gap-4">
      <!-- LLM Model Card -->
      <Card customClass="p-5">
        <h3 class="text-sm font-semibold text-[#1a2332] mb-4">Modelo de Lenguaje (LLM)</h3>
        <div class="flex flex-col gap-3">
          <div>
            <label class="text-xs text-[#6b7a90] mb-1 block">Modelo LLM activo en Ollama</label>
            <div class="flex items-center justify-between px-3 py-2.5 border border-gray-200 rounded-lg bg-gray-50 text-[#1a2332] text-xs">
              <div class="flex items-center gap-2">
                <span class="w-2 h-2 rounded-full bg-[#00aea7]" />
                <span class="font-semibold text-[#1a2332]">{{ llmModelName }}</span>
              </div>
            </div>
            <p v-if="installedModels.length > 0" class="text-[10px] text-gray-400 mt-1">
              Detectado(s) en Ollama: {{ installedModels.join(', ') }}
            </p>
          </div>
          <div>
            <label class="text-xs text-[#6b7a90] mb-1 block">Umbral de coincidencia difusa (Fuzzy Matching)</label>
            <div class="flex items-center gap-3">
              <input
                type="range"
                min="50"
                max="99"
                v-model="threshold"
                class="flex-1 accent-[#00aea7]"
              />
              <span class="text-xs font-bold text-[#00aea7]">{{ threshold }}%</span>
            </div>
            <p class="text-[11px] text-gray-400 mt-1">Candidatos bajo este umbral se marcan como "Coincidencia dudosa".</p>
          </div>
        </div>
      </Card>

      <!-- DSpace-CRIS Connection Card -->
      <Card customClass="p-5">
        <h3 class="text-sm font-semibold text-[#1a2332] mb-4">Conexiones DSpace-CRIS USACH</h3>
        <div class="flex flex-col gap-3">
          <div>
            <label class="text-xs text-[#6b7a90] mb-1 block">URL base DSpace REST API</label>
            <input
              type="text"
              v-model="dspaceUrl"
              class="w-full px-3 py-2 text-xs border border-gray-200 rounded-lg bg-gray-50 text-[#1a2332]"
            />
          </div>
          <div>
            <label class="text-xs text-[#6b7a90] mb-1 block">Token API / Credencial Institucional</label>
            <input
              type="password"
              value="••••••••••••••••••••••••"
              class="w-full px-3 py-2 text-xs border border-gray-200 rounded-lg bg-gray-50 text-[#1a2332]"
            />
          </div>
          <div>
            <label class="text-xs text-[#6b7a90] mb-1 block">Modo de integración y seguridad</label>
            <input
              type="text"
              readonly
              value="Staging / Pre-incorporación (Sin modificar BD productiva)"
              class="w-full px-3 py-2 text-xs border border-gray-200 rounded-lg bg-gray-100 text-gray-700"
            />
          </div>
        </div>
      </Card>

      <!-- External Sources Toggles -->
      <Card customClass="p-5 xl:col-span-2">
        <div class="flex items-center justify-between flex-wrap gap-2 mb-4">
          <div>
            <h3 class="text-sm font-semibold text-[#1a2332]">Fuentes de enriquecimiento habilitadas</h3>
            <p class="text-[11px] text-[#6b7a90] mt-0.5">
              Active o desactive las APIs científicas externas que consulta MS1 durante el enriquecimiento.
            </p>
          </div>
          <span v-if="loadingSources" class="text-[11px] text-[#00aea7] font-medium">Cargando fuentes desde MS1...</span>
        </div>

        <div class="grid grid-cols-1 sm:grid-cols-2 lg:grid-cols-3 xl:grid-cols-5 gap-3">
          <div
            v-for="api in sourceToggles"
            :key="api.name"
            class="flex items-center justify-between p-3 rounded-lg border transition-colors"
            :class="api.enabled ? 'border-teal-200/80 bg-teal-50/30' : 'border-gray-200 bg-gray-50'"
          >
            <div>
              <span class="text-xs font-semibold text-[#1a2332] block">{{ api.name }}</span>
              <span class="text-[10px]" :class="api.enabled ? 'text-emerald-700 font-medium' : 'text-gray-400'">
                {{ api.enabled ? 'Habilitada' : 'Deshabilitada' }}
              </span>
            </div>
            <button
              type="button"
              @click="api.enabled = !api.enabled"
              :class="[
                'w-9 h-5 rounded-full transition-colors relative cursor-pointer shrink-0',
                api.enabled ? 'bg-[#00aea7]' : 'bg-gray-300'
              ]"
              :title="api.enabled ? `Deshabilitar ${api.name}` : `Habilitar ${api.name}`"
            >
              <div
                :class="[
                  'absolute top-0.5 h-4 w-4 rounded-full bg-white shadow transition-transform',
                  api.enabled ? 'right-0.5' : 'left-0.5'
                ]"
              />
            </button>
          </div>
        </div>

        <div v-if="saveMessage" class="mt-3 p-2.5 rounded-lg text-xs font-medium" :class="saveMessage.type === 'error' ? 'bg-red-50 text-red-700 border border-red-200' : 'bg-emerald-50 text-emerald-700 border border-emerald-200'">
          {{ saveMessage.text }}
        </div>

        <div class="mt-4 flex gap-2">
          <button
            @click="saveConfig"
            :disabled="savingSources"
            class="px-4 py-2 text-xs font-medium text-white rounded-lg hover:opacity-90 cursor-pointer disabled:opacity-50"
            style="background: #00aea7"
          >
            {{ savingSources ? 'Guardando...' : 'Guardar cambios' }}
          </button>
          <button
            type="button"
            @click="cancelSourceChanges"
            :disabled="savingSources"
            class="px-4 py-2 text-xs font-medium text-[#6b7a90] border border-gray-200 rounded-lg hover:bg-gray-50 cursor-pointer disabled:opacity-50"
          >
            Cancelar
          </button>
        </div>
      </Card>
    </div>
  </div>
</template>

<script setup lang="ts">
import { ref, onMounted } from 'vue'
import { RefreshCw } from 'lucide-vue-next'
import Card from '../components/common/Card.vue'
import SectionHeader from '../components/common/SectionHeader.vue'
import { systemService } from '../services/systemService'
import { retrievalService } from '../services/retrievalService'
import type { ServiceStatus } from '../types'

const threshold = ref(85)
const dspaceUrl = ref('https://repositorio.usach.cl/server/api')
const checking = ref(false)
const llmModelName = ref('llama3.2 / Ollama')
const installedModels = ref<string[]>([])
const loadingSources = ref(false)
const savingSources = ref(false)
const saveMessage = ref<{ type: 'success' | 'error'; text: string } | null>(null)

const services = ref<ServiceStatus[]>([
  { name: 'MS4 Orquestador', service: 'ms4_orchestrator', port: 8000, url: 'http://localhost:8000', status: 'online' },
  { name: 'MS1 Recuperación', service: 'ms1_retrieval', port: 8001, url: 'http://localhost:8001', status: 'online' },
  { name: 'MS2 Clasificación LLM', service: 'ms2_classification', port: 8002, url: 'http://localhost:8002', status: 'online' },
  { name: 'MS3 Autenticación OIDC', service: 'ms3_auth', port: 8003, url: 'http://localhost:8003', status: 'online' },
])

const sourceToggles = ref<Array<{ id?: number; name: string; enabled: boolean; originalEnabled: boolean }>>([
  { name: 'Crossref', enabled: true, originalEnabled: true },
  { name: 'OpenAlex', enabled: true, originalEnabled: true },
  { name: 'Unpaywall', enabled: true, originalEnabled: true },
  { name: 'Semantic Scholar', enabled: true, originalEnabled: true },
  { name: 'Europe PMC', enabled: true, originalEnabled: true },
])

const loadSources = async () => {
  loadingSources.value = true
  try {
    const realSources = await retrievalService.getSources()
    if (realSources && realSources.length > 0) {
      sourceToggles.value = realSources.map((s) => ({
        id: s.id,
        name: s.name,
        enabled: s.isActive !== undefined ? Boolean(s.isActive) : true,
        originalEnabled: s.isActive !== undefined ? Boolean(s.isActive) : true
      }))
    }
  } catch (err) {
    console.error('Error cargando fuentes desde MS1:', err)
  } finally {
    loadingSources.value = false
  }
}

const checkServices = async () => {
  checking.value = true
  try {
    const res = await systemService.checkAllServices()
    services.value = res
  } catch {
    // Keep defaults
  } finally {
    checking.value = false
  }
}

const saveConfig = async () => {
  savingSources.value = true
  saveMessage.value = null
  try {
    const changed = sourceToggles.value.filter(s => s.enabled !== s.originalEnabled)
    for (const s of changed) {
      await retrievalService.updateSourceStatus(s.id ?? s.name, s.enabled)
      s.originalEnabled = s.enabled
    }
    saveMessage.value = {
      type: 'success',
      text: changed.length > 0
        ? `Configuración guardada: se actualizó el estado de ${changed.length} fuente(s) en MS1.`
        : 'Configuración guardada exitosamente.'
    }
  } catch (err: any) {
    saveMessage.value = {
      type: 'error',
      text: `Error guardando fuentes en MS1: ${err?.response?.data?.detail || err.message || err}`
    }
  } finally {
    savingSources.value = false
  }
}

const cancelSourceChanges = () => {
  for (const s of sourceToggles.value) {
    s.enabled = s.originalEnabled
  }
  saveMessage.value = null
}

const loadModelInfo = async () => {
  const info = await systemService.getLlmModelInfo()
  llmModelName.value = `${info.active_model} / ${info.provider}`
  installedModels.value = info.installed_models || []
}

onMounted(() => {
  checkServices()
  loadSources()
  loadModelInfo()
})
</script>

