<template>
  <div class="h-full overflow-y-auto space-y-6">
    <SectionHeader
      title="Gestión de Usuarios y Control de Permisos"
      description="Panel administrativo para aprobar solicitudes de acceso institucional, modificar roles y revocar privilegios en el sistema."
    />

    <!-- Stats bar -->
    <div class="grid grid-cols-1 sm:grid-cols-2 lg:grid-cols-4 gap-4">
      <Card
        v-for="(s, idx) in stats"
        :key="idx"
        customClass="p-4 flex items-center justify-between border border-gray-100 bg-white"
      >
        <div>
          <p class="text-[11px] text-[#6b7a90] mb-1 font-medium">{{ s.label }}</p>
          <p class="text-2xl font-bold" :style="{ color: s.color }">{{ s.value }}</p>
        </div>
        <div class="w-11 h-11 rounded-xl flex items-center justify-center bg-gray-50 text-gray-600">
          <component :is="s.icon" :size="20" :style="{ color: s.color }" />
        </div>
      </Card>
    </div>

    <!-- Notificación Toast -->
    <div
      v-if="toast"
      class="p-3 rounded-xl border text-xs flex items-center justify-between shadow-sm transition-all"
      :class="toast.type === 'error' ? 'bg-red-50 border-red-200 text-red-800' : 'bg-emerald-50 border-emerald-200 text-emerald-800'"
    >
      <div class="flex items-center gap-2">
        <CheckCircle2 v-if="toast.type !== 'error'" :size="15" class="text-emerald-600 shrink-0" />
        <AlertCircle v-else :size="15" class="text-red-600 shrink-0" />
        <span class="font-medium">{{ toast.message }}</span>
      </div>
      <button @click="toast = null" class="font-bold ml-3 opacity-70 hover:opacity-100 cursor-pointer">✕</button>
    </div>

    <!-- TABLA 1: Solicitudes de Acceso Pendientes -->
    <Card>
      <div class="flex flex-wrap items-center justify-between gap-3 p-4 border-b border-gray-100 bg-amber-50/40">
        <div class="flex items-center gap-2.5">
          <div class="w-8 h-8 rounded-lg bg-amber-100 text-amber-700 flex items-center justify-center">
            <Clock :size="16" />
          </div>
          <div>
            <div class="flex items-center gap-2">
              <h3 class="text-sm font-bold text-[#1a2332]">Solicitudes de Acceso Pendientes</h3>
              <span
                v-if="pendingRequests.length > 0"
                class="px-2 py-0.5 text-[10px] font-bold rounded-full bg-amber-100 text-amber-800 border border-amber-200"
              >
                {{ pendingRequests.length }} pendiente(s)
              </span>
            </div>
            <p class="text-[11px] text-[#6b7a90]">
              Nuevos usuarios con correo institucional (@usach.cl) que solicitaron acceso con Perfil Académico y esperan aprobación.
            </p>
          </div>
        </div>

        <div class="flex items-center gap-2">
          <div class="relative w-64">
            <Search :size="14" class="absolute left-3 top-1/2 -translate-y-1/2 text-[#6b7a90]" />
            <input
              type="text"
              placeholder="Buscar solicitud por nombre o correo..."
              v-model="pendingSearch"
              class="w-full pl-9 pr-3 py-1.5 text-xs border border-gray-200 rounded-lg bg-white focus:outline-none focus:ring-2 focus:ring-amber-500/20 focus:border-amber-500"
            />
          </div>
          <button
            @click="loadRealUsers"
            :disabled="loading"
            class="p-1.5 text-[#6b7a90] hover:text-[#00aea7] bg-white border border-gray-200 rounded-lg cursor-pointer"
            title="Actualizar listado"
          >
            <RefreshCw :size="14" :class="{ 'animate-spin': loading }" />
          </button>
        </div>
      </div>

      <div class="overflow-x-auto">
        <table class="w-full">
          <thead>
            <tr class="border-b border-gray-100 bg-slate-50/80">
              <th
                v-for="h in ['Solicitante / Correo Institucional', 'Rol Solicitado', 'ORCID', 'Fecha Solicitud', 'Estado', 'Acciones']"
                :key="h"
                class="text-left px-4 py-3 text-[11px] font-semibold text-[#6b7a90] uppercase tracking-wide"
              >
                {{ h }}
              </th>
            </tr>
          </thead>
          <tbody>
            <tr v-if="loading">
              <td colspan="6" class="text-center py-8 text-slate-500 text-xs">
                Cargando solicitudes pendientes...
              </td>
            </tr>
            <tr v-else-if="filteredPendingRequests.length === 0">
              <td colspan="6" class="text-center py-8 text-slate-500 text-xs">
                {{ pendingSearch.trim()
                  ? `No se encontraron solicitudes que coincidan con "${pendingSearch}".`
                  : 'No hay solicitudes de acceso pendientes de aprobación en este momento.' }}
              </td>
            </tr>
            <tr
              v-else
              v-for="req in paginatedPendingRequests"
              :key="req.rawId"
              class="border-b border-gray-50 hover:bg-amber-50/20 transition-colors"
            >
              <td class="px-4 py-3">
                <div class="flex items-center gap-3">
                  <div class="w-8 h-8 rounded-full bg-amber-100 text-amber-800 flex items-center justify-center font-bold text-xs shrink-0">
                    {{ getInitials(req.name) }}
                  </div>
                  <div>
                    <p class="text-xs font-bold text-[#1a2332]">{{ req.name }}</p>
                    <p class="text-[11px] text-[#6b7a90] font-mono">{{ req.email }}</p>
                  </div>
                </div>
              </td>
              <td class="px-4 py-3">
                <span class="text-xs font-semibold px-2.5 py-1 bg-blue-50 text-blue-700 rounded-md border border-blue-100">
                  Perfil Académico
                </span>
              </td>
              <td class="px-4 py-3 text-xs font-mono text-slate-600">
                {{ req.orcid || 'No informado' }}
              </td>
              <td class="px-4 py-3 text-xs text-[#6b7a90]">
                {{ req.lastActive }}
              </td>
              <td class="px-4 py-3">
                <span class="inline-flex items-center gap-1.5 px-2.5 py-1 rounded-full text-xs font-medium bg-amber-50 text-amber-700 border border-amber-200">
                  <span class="w-1.5 h-1.5 rounded-full bg-amber-500" />
                  Pendiente de Aprobación
                </span>
              </td>
              <td class="px-4 py-3">
                <div class="flex items-center gap-2">
                  <button
                    @click="approveRequest(req)"
                    :disabled="processingId === req.rawId"
                    class="flex items-center gap-1 px-3 py-1.5 text-xs font-semibold text-white bg-emerald-600 hover:bg-emerald-700 rounded-lg shadow-xs transition-colors cursor-pointer disabled:opacity-50"
                  >
                    <UserCheck :size="13" />
                    <span>Aprobar</span>
                  </button>
                  <button
                    @click="rejectRequest(req)"
                    :disabled="processingId === req.rawId"
                    class="flex items-center gap-1 px-2.5 py-1.5 text-xs font-medium text-red-600 bg-red-50/60 hover:bg-red-100 border border-red-200 rounded-lg transition-colors cursor-pointer disabled:opacity-50"
                  >
                    <UserX :size="13" />
                    <span>Rechazar</span>
                  </button>
                </div>
              </td>
            </tr>
          </tbody>
        </table>
      </div>
      <Pagination
        v-if="filteredPendingRequests.length > 0"
        v-model:current-page="pendingCurrentPage"
        v-model:page-size="pendingPageSize"
        :total-items="filteredPendingRequests.length"
      />
    </Card>

    <!-- TABLA 2: Usuarios del Sistema -->
    <Card>
      <!-- Toolbar -->
      <div class="flex flex-wrap items-center justify-between gap-3 p-4 border-b border-gray-50 bg-slate-50/40">
        <div class="flex items-center gap-3 flex-1 min-w-[280px] flex-wrap">
          <h3 class="text-sm font-bold text-[#1a2332] mr-2">Usuarios del Sistema</h3>
          <div class="relative flex-1 max-w-xs min-w-[200px]">
            <Search :size="14" class="absolute left-3 top-1/2 -translate-y-1/2 text-[#6b7a90]" />
            <input
              type="text"
              placeholder="Buscar por nombre, correo o ID..."
              v-model="search"
              class="w-full pl-9 pr-3 py-2 text-xs border border-gray-200 rounded-lg bg-white focus:outline-none focus:ring-2 focus:ring-[#00aea7]/20 focus:border-[#00aea7]"
            />
          </div>
          <div class="flex gap-1">
            <button
              v-for="f in ['Todos', 'Activo', 'Revocado']"
              :key="f"
              @click="statusFilter = f"
              class="px-3 py-1.5 text-xs rounded-lg font-medium transition-all cursor-pointer"
              :style="{
                background: statusFilter === f ? '#00aea7' : '#f0f4f8',
                color: statusFilter === f ? '#fff' : '#6b7a90',
              }"
            >
              {{ f }}
            </button>
          </div>
        </div>

        <button
          @click="isCreateModalOpen = true"
          class="flex items-center gap-1.5 px-4 py-2 text-xs font-medium text-white bg-[#00aea7] hover:bg-[#009b95] rounded-xl shadow-sm transition-all cursor-pointer"
        >
          <UserPlus :size="15" />
          <span>Crear Usuario y Asignar Permiso</span>
        </button>
      </div>

      <!-- Table -->
      <div class="overflow-x-auto">
        <table class="w-full">
          <thead>
            <tr class="border-b border-gray-100 bg-slate-50/80">
              <th
                v-for="h in ['Usuario / Correo', 'Rol & Departamento', 'Permisos Asignados', 'Estado', 'Última Actividad', 'Acciones']"
                :key="h"
                class="text-left px-4 py-3.5 text-[11px] font-semibold text-[#6b7a90] uppercase tracking-wide"
              >
                {{ h }}
              </th>
            </tr>
          </thead>
          <tbody>
            <tr v-if="loading">
              <td colspan="6" class="text-center py-12 text-slate-500 text-xs">
                <div class="inline-block w-4 h-4 border-2 border-[#00aea7] border-t-transparent rounded-full animate-spin mr-2"></div>
                Cargando usuarios registrados desde MS3 Auth...
              </td>
            </tr>
            <tr v-else-if="filteredUsers.length === 0">
              <td colspan="6" class="text-center py-12 text-slate-500 text-xs">
                No hay usuarios registrados en el sistema que coincidan con el filtro.
              </td>
            </tr>
            <tr
              v-else
              v-for="u in paginatedUsers"
              :key="u.rawId"
              :class="['border-b border-gray-50 transition-colors', u.status === 'Revocado' ? 'bg-red-50/20' : 'hover:bg-gray-50/50']"
            >
              <td class="px-4 py-3.5">
                <div class="flex items-center gap-3">
                  <div
                    :class="[
                      'w-9 h-9 rounded-full flex items-center justify-center font-bold text-xs shrink-0',
                      u.status === 'Revocado' ? 'bg-red-100 text-red-700' : 'bg-[#00aea7]/10 text-[#00aea7]'
                    ]"
                  >
                    {{ getInitials(u.name) }}
                  </div>
                  <div>
                    <p class="text-xs font-bold text-[#1a2332]">{{ u.name }}</p>
                    <p class="text-[11px] text-[#6b7a90]">{{ u.email }}</p>
                  </div>
                </div>
              </td>
              <td class="px-4 py-3.5">
                <p class="text-xs font-medium text-[#1a2332]">{{ u.role }}</p>
                <p class="text-[11px] text-[#6b7a90]">{{ u.department }}</p>
              </td>
              <td class="px-4 py-3.5 max-w-xs">
                <div class="flex flex-wrap gap-1">
                  <span
                    v-for="(p, i) in u.permissions.slice(0, 2)"
                    :key="i"
                    class="text-[10px] font-medium px-2 py-0.5 bg-slate-100 text-slate-700 rounded-md border border-slate-200/60"
                  >
                    {{ p }}
                  </span>
                  <span
                    v-if="u.permissions.length > 2"
                    class="text-[10px] font-semibold px-1.5 py-0.5 bg-teal-50 text-teal-700 rounded-md border border-teal-200"
                  >
                    +{{ u.permissions.length - 2 }} más
                  </span>
                </div>
              </td>
              <td class="px-4 py-3.5">
                <span
                  :class="[
                    'inline-flex items-center gap-1.5 px-2.5 py-1 rounded-full text-xs font-medium',
                    u.status === 'Activo' ? 'bg-emerald-50 text-emerald-700 border border-emerald-200' : 'bg-red-50 text-red-700 border border-red-200'
                  ]"
                >
                  <span :class="['w-1.5 h-1.5 rounded-full', u.status === 'Activo' ? 'bg-emerald-500' : 'bg-red-500']" />
                  {{ u.status }}
                </span>
              </td>
              <td class="px-4 py-3.5 text-xs text-[#6b7a90]">{{ u.lastActive }}</td>
              <td class="px-4 py-3.5">
                <div class="flex items-center gap-2">
                  <button
                    @click="openEditUser(u)"
                    class="flex items-center gap-1 px-2.5 py-1 text-xs font-medium text-slate-700 bg-white border border-gray-200 rounded-lg hover:bg-slate-50 cursor-pointer"
                    title="Modificar rol, nombre o permisos del usuario"
                  >
                    <Key :size="13" class="text-[#00aea7]" />
                    <span>Modificar</span>
                  </button>
                  <button
                    @click="toggleRevoke(u)"
                    :disabled="processingId === u.rawId"
                    :class="[
                      'flex items-center gap-1 px-2.5 py-1 text-xs font-medium rounded-lg border transition-colors cursor-pointer disabled:opacity-50',
                      u.status === 'Activo' ? 'text-red-600 border-red-200 bg-red-50/40 hover:bg-red-50' : 'text-emerald-700 border-emerald-200 bg-emerald-50/40 hover:bg-emerald-50'
                    ]"
                    :title="u.status === 'Activo' ? 'Revocar acceso al sistema' : 'Reactivar acceso al sistema'"
                  >
                    <component :is="u.status === 'Activo' ? UserX : UserCheck" :size="13" />
                    <span>{{ u.status === 'Activo' ? 'Revocar' : 'Reactivar' }}</span>
                  </button>
                </div>
              </td>
            </tr>
          </tbody>
        </table>
      </div>
      <Pagination
        v-if="filteredUsers.length > 0"
        v-model:current-page="usersCurrentPage"
        v-model:page-size="usersPageSize"
        :total-items="filteredUsers.length"
      />
    </Card>

    <!-- Modal Crear Usuario -->
    <div
      v-if="isCreateModalOpen"
      @click.self="isCreateModalOpen = false"
      class="fixed inset-0 bg-slate-900/50 backdrop-blur-sm z-50 flex items-center justify-center p-4"
    >
      <div class="bg-white rounded-2xl shadow-2xl max-w-lg w-full border border-gray-100 overflow-hidden flex flex-col">
        <div class="flex items-center justify-between px-6 py-4 border-b border-gray-100 bg-slate-50/50">
          <div class="flex items-center gap-2.5">
            <div class="w-9 h-9 rounded-xl bg-[#00aea7]/10 text-[#00aea7] flex items-center justify-center font-bold">
              <UserPlus :size="18" />
            </div>
            <div>
              <h3 class="text-sm font-bold text-slate-800">Crear Usuario y Permisos</h3>
              <p class="text-[11px] text-slate-500">Asigne un nuevo rol institucional al sistema</p>
            </div>
          </div>
          <button @click="isCreateModalOpen = false" class="p-1.5 text-slate-400 hover:text-slate-600 cursor-pointer">
            <X :size="18" />
          </button>
        </div>

        <form @submit.prevent="handleCreateUser" class="p-6 space-y-4 max-h-[75vh] overflow-y-auto">
          <div class="grid grid-cols-2 gap-3">
            <div>
              <label class="text-xs font-semibold text-slate-700 block mb-1">Nombres</label>
              <input
                type="text"
                required
                placeholder="Ej: Carlos"
                v-model="newUserName"
                class="w-full px-3 py-2 text-xs border border-gray-200 rounded-lg focus:outline-none focus:ring-2 focus:ring-[#00aea7]/20 focus:border-[#00aea7]"
              />
            </div>
            <div>
              <label class="text-xs font-semibold text-slate-700 block mb-1">Apellidos</label>
              <input
                type="text"
                required
                placeholder="Ej: Fuentes"
                v-model="newUserLastName"
                class="w-full px-3 py-2 text-xs border border-gray-200 rounded-lg focus:outline-none focus:ring-2 focus:ring-[#00aea7]/20 focus:border-[#00aea7]"
              />
            </div>
          </div>

          <div>
            <label class="text-xs font-semibold text-slate-700 block mb-1">Correo Institucional</label>
            <input
              type="email"
              required
              placeholder="carlos.fuentes@usach.cl"
              v-model="newUserEmail"
              class="w-full px-3 py-2 text-xs border border-gray-200 rounded-lg focus:outline-none focus:ring-2 focus:ring-[#00aea7]/20 focus:border-[#00aea7]"
            />
          </div>

          <div class="grid grid-cols-2 gap-3">
            <div>
              <label class="text-xs font-semibold text-slate-700 block mb-1">Rol Asignado</label>
              <select
                v-model="newUserRole"
                class="w-full px-3 py-2 text-xs border border-gray-200 rounded-lg bg-white"
              >
                <option value="Admin">Administrador</option>
                <option value="Curador_VRIIC">Curador VRIIC</option>
                <option value="Academico">Perfil Académico</option>
              </select>
            </div>
            <div>
              <label class="text-xs font-semibold text-slate-700 block mb-1">ORCID (Opcional)</label>
              <input
                type="text"
                placeholder="0000-0001-2345-6789"
                v-model="newUserOrcid"
                class="w-full px-3 py-2 text-xs border border-gray-200 rounded-lg font-mono"
              />
            </div>
          </div>

          <div class="pt-4 border-t border-gray-100 flex items-center justify-end gap-2">
            <button
              type="button"
              @click="isCreateModalOpen = false"
              class="px-4 py-2 text-xs font-medium text-slate-600 hover:bg-slate-100 rounded-lg cursor-pointer"
            >
              Cancelar
            </button>
            <button
              type="submit"
              class="px-4 py-2 text-xs font-semibold text-white bg-[#00aea7] hover:bg-[#009b95] rounded-lg shadow-sm cursor-pointer"
            >
              Guardar Usuario
            </button>
          </div>
        </form>
      </div>
    </div>

    <!-- Modal Modificar Usuario y Permisos -->
    <div
      v-if="editingUser"
      @click.self="editingUser = null"
      class="fixed inset-0 bg-slate-900/50 backdrop-blur-sm z-50 flex items-center justify-center p-4"
    >
      <div class="bg-white rounded-2xl shadow-2xl max-w-lg w-full border border-gray-100 overflow-hidden flex flex-col">
        <div class="flex items-center justify-between px-6 py-4 border-b border-gray-100 bg-slate-50/50">
          <div class="flex items-center gap-2.5">
            <div class="w-9 h-9 rounded-xl bg-[#00aea7]/10 text-[#00aea7] flex items-center justify-center font-bold">
              <Key :size="18" />
            </div>
            <div>
              <h3 class="text-sm font-bold text-slate-800">Modificar Usuario y Permisos</h3>
              <p class="text-[11px] text-slate-500">{{ editingUser.email }}</p>
            </div>
          </div>
          <button @click="editingUser = null" class="p-1.5 text-slate-400 hover:text-slate-600 cursor-pointer">
            <X :size="18" />
          </button>
        </div>

        <form @submit.prevent="handleSaveEditUser" class="p-6 space-y-4">
          <div class="grid grid-cols-2 gap-3">
            <div>
              <label class="text-xs font-semibold text-slate-700 block mb-1">Nombres</label>
              <input
                type="text"
                required
                v-model="editForm.name"
                class="w-full px-3 py-2 text-xs border border-gray-200 rounded-lg focus:outline-none focus:ring-2 focus:ring-[#00aea7]/20 focus:border-[#00aea7]"
              />
            </div>
            <div>
              <label class="text-xs font-semibold text-slate-700 block mb-1">Apellidos</label>
              <input
                type="text"
                required
                v-model="editForm.last_name"
                class="w-full px-3 py-2 text-xs border border-gray-200 rounded-lg focus:outline-none focus:ring-2 focus:ring-[#00aea7]/20 focus:border-[#00aea7]"
              />
            </div>
          </div>

          <div class="grid grid-cols-2 gap-3">
            <div>
              <label class="text-xs font-semibold text-slate-700 block mb-1">Rol Institucional</label>
              <select
                v-model="editForm.role_name"
                class="w-full px-3 py-2 text-xs border border-gray-200 rounded-lg bg-white"
              >
                <option value="Admin">Administrador</option>
                <option value="Curador_VRIIC">Curador VRIIC</option>
                <option value="Academico">Perfil Académico</option>
              </select>
            </div>
            <div>
              <label class="text-xs font-semibold text-slate-700 block mb-1">ORCID</label>
              <input
                type="text"
                placeholder="0000-0001-2345-6789"
                v-model="editForm.orcid"
                class="w-full px-3 py-2 text-xs border border-gray-200 rounded-lg font-mono"
              />
            </div>
          </div>

          <div class="flex items-center gap-2 pt-1">
            <input
              id="edit-active-toggle"
              type="checkbox"
              v-model="editForm.is_active"
              class="rounded border-gray-300 text-[#00aea7] focus:ring-[#00aea7] w-4 h-4 accent-[#00aea7] cursor-pointer"
            />
            <label for="edit-active-toggle" class="text-xs font-medium text-slate-700 cursor-pointer">
              Usuario con acceso activo al sistema
            </label>
          </div>

          <div class="pt-4 border-t border-gray-100 flex items-center justify-end gap-2">
            <button
              type="button"
              @click="editingUser = null"
              class="px-4 py-2 text-xs font-medium text-slate-600 hover:bg-slate-100 rounded-lg cursor-pointer"
            >
              Cancelar
            </button>
            <button
              type="submit"
              :disabled="savingEdit"
              class="px-4 py-2 text-xs font-semibold text-white bg-[#00aea7] hover:bg-[#009b95] rounded-lg shadow-sm cursor-pointer disabled:opacity-50"
            >
              {{ savingEdit ? 'Guardando...' : 'Guardar Cambios' }}
            </button>
          </div>
        </form>
      </div>
    </div>
  </div>
</template>

<script setup lang="ts">
import { ref, computed, watch, onMounted } from 'vue'
import {
  Search,
  UserPlus,
  Users,
  UserCheck,
  UserX,
  Key,
  X,
  Clock,
  RefreshCw,
  CheckCircle2,
  AlertCircle
} from 'lucide-vue-next'
import Card from '../components/common/Card.vue'
import SectionHeader from '../components/common/SectionHeader.vue'
import Pagination from '../components/common/Pagination.vue'
import { authService } from '../services/authService'
import { auditService } from '../services/auditService'

interface UserItem {
  id: string
  rawId: string
  firstName: string
  lastName: string
  name: string
  email: string
  role: string
  rawRole: string
  status: 'Activo' | 'Revocado' | 'Pendiente'
  approvalStatus: string
  permissions: string[]
  department: string
  orcid?: string
  lastActive: string
  isActive: boolean
}

const allUsers = ref<UserItem[]>([])
const loading = ref(true)
const processingId = ref<string | null>(null)
const toast = ref<{ type: 'success' | 'error'; message: string } | null>(null)

// Filtros y paginación Solicitudes Pendientes
const pendingSearch = ref('')
const pendingCurrentPage = ref(1)
const pendingPageSize = ref(10)

// Filtros y paginación Usuarios del Sistema
const search = ref('')
const statusFilter = ref('Todos')
const usersCurrentPage = ref(1)
const usersPageSize = ref(10)

// Modal Crear Usuario
const isCreateModalOpen = ref(false)
const newUserName = ref('')
const newUserLastName = ref('')
const newUserEmail = ref('')
const newUserRole = ref('Curador_VRIIC')
const newUserOrcid = ref('')

// Modal Modificar Usuario
const editingUser = ref<UserItem | null>(null)
const savingEdit = ref(false)
const editForm = ref({
  name: '',
  last_name: '',
  role_name: 'Academico',
  orcid: '',
  is_active: true
})

watch(pendingSearch, () => {
  pendingCurrentPage.value = 1
})

watch([search, statusFilter], () => {
  usersCurrentPage.value = 1
})

const showToast = (message: string, type: 'success' | 'error' = 'success') => {
  toast.value = { type, message }
  setTimeout(() => {
    if (toast.value?.message === message) {
      toast.value = null
    }
  }, 6000)
}

const mapRoleDisplay = (rawRole?: string): string => {
  if (rawRole === 'Admin' || rawRole === 'Administrador') return 'Administrador'
  if (rawRole === 'Curador_VRIIC' || rawRole === 'Curador') return 'Curador VRIIC'
  return 'Perfil Académico'
}

const mapPermissions = (rawRole?: string): string[] => {
  if (rawRole === 'Admin' || rawRole === 'Administrador') {
    return ['Gestión total del sistema', 'Aprobar/Revocar usuarios', 'Aprobación de metadatos', 'Configuración']
  }
  if (rawRole === 'Curador_VRIIC' || rawRole === 'Curador') {
    return ['Aprobación de metadatos', 'Validación técnica', 'Ver monitoreo y alertas']
  }
  return ['Validación de publicaciones propias (ORCID)', 'Lectura de catálogo científico']
}

const loadRealUsers = async () => {
  loading.value = true
  try {
    const list = await authService.listUsers()
    allUsers.value = list.map((u, idx) => {
      const rRole = u.rawRole || u.role || 'Academico'
      const appStatus = u.approvalStatus || 'APPROVED'
      return {
        id: `USR-${String(idx + 1).padStart(3, '0')}`,
        rawId: u.id,
        firstName: u.name || 'Usuario',
        lastName: u.lastName || 'USACH',
        name: u.fullName || u.name || 'Usuario USACH',
        email: u.email || 'usuario@usach.cl',
        role: mapRoleDisplay(rRole),
        rawRole: rRole === 'Administrador' ? 'Admin' : rRole === 'Curador' ? 'Curador_VRIIC' : rRole,
        status: appStatus === 'PENDING' ? 'Pendiente' : (u.isActive ? 'Activo' : 'Revocado'),
        approvalStatus: appStatus,
        isActive: u.isActive,
        orcid: u.orcid || '',
        permissions: mapPermissions(rRole),
        department: 'Universidad de Santiago de Chile',
        lastActive: u.createdAt ? new Date(u.createdAt).toLocaleDateString('es-CL') : 'Sesión institucional'
      }
    })
  } catch (err) {
    console.error('Error cargando usuarios reales:', err)
  } finally {
    loading.value = false
  }
}

onMounted(() => {
  loadRealUsers()
})

// Solicitudes pendientes (approvalStatus === 'PENDING')
const pendingRequests = computed(() => allUsers.value.filter(u => u.approvalStatus === 'PENDING'))

const filteredPendingRequests = computed(() => {
  const q = pendingSearch.value.trim().toLowerCase()
  if (!q) return pendingRequests.value
  return pendingRequests.value.filter(u =>
    u.name.toLowerCase().includes(q) ||
    u.email.toLowerCase().includes(q) ||
    u.id.toLowerCase().includes(q)
  )
})

const paginatedPendingRequests = computed(() => {
  const start = (pendingCurrentPage.value - 1) * pendingPageSize.value
  return filteredPendingRequests.value.slice(start, start + pendingPageSize.value)
})

// Usuarios aprobados del sistema (approvalStatus === 'APPROVED')
const systemUsers = computed(() => allUsers.value.filter(u => u.approvalStatus === 'APPROVED'))

const stats = computed(() => [
  { label: 'Total usuarios del sistema', value: systemUsers.value.length, color: '#1565C0', icon: Users },
  { label: 'Permisos activos', value: systemUsers.value.filter(u => u.status === 'Activo').length, color: '#00aea7', icon: UserCheck },
  { label: 'Accesos revocados', value: systemUsers.value.filter(u => u.status === 'Revocado').length, color: '#d32f2f', icon: UserX },
  { label: 'Solicitudes pendientes', value: pendingRequests.value.length, color: '#F57C00', icon: Clock },
])

const filteredUsers = computed(() => {
  return systemUsers.value.filter(u => {
    const s = search.value.toLowerCase()
    const matchSearch = u.name.toLowerCase().includes(s) || u.email.toLowerCase().includes(s) || u.id.toLowerCase().includes(s)
    const matchStatus = statusFilter.value === 'Todos' || u.status === statusFilter.value
    return matchSearch && matchStatus
  })
})

const paginatedUsers = computed(() => {
  const start = (usersCurrentPage.value - 1) * usersPageSize.value
  return filteredUsers.value.slice(start, start + usersPageSize.value)
})

const getInitials = (name: string) => {
  return name.split(' ').map(n => n[0]).slice(0, 2).join('').toUpperCase()
}

const approveRequest = async (req: UserItem) => {
  processingId.value = req.rawId
  try {
    const admin = authService.getStoredUser()
    await authService.approveUserRequest(req.rawId, 'Academico', admin?.id)
    showToast(`Solicitud de ${req.email} aprobada con Perfil Académico. El usuario ya forma parte del sistema.`)
    await loadRealUsers()
  } catch (err: any) {
    showToast(`Error aprobando solicitud de ${req.email}: ${err?.response?.data?.detail || err.message || err}`, 'error')
  } finally {
    processingId.value = null
  }
}

const rejectRequest = async (req: UserItem) => {
  const reason = window.prompt(
    `Indique el motivo para rechazar la solicitud de ${req.email}:`,
    'Solicitud rechazada por el Administrador'
  )
  if (reason === null) return
  processingId.value = req.rawId
  try {
    const admin = authService.getStoredUser()
    await authService.rejectUserRequest(req.rawId, reason.trim() || undefined, admin?.id)
    showToast(`Solicitud de ${req.email} rechazada.`)
    await loadRealUsers()
  } catch (err: any) {
    showToast(`Error rechazando solicitud: ${err?.response?.data?.detail || err.message || err}`, 'error')
  } finally {
    processingId.value = null
  }
}

const openEditUser = (u: UserItem) => {
  editingUser.value = u
  editForm.value = {
    name: u.firstName,
    last_name: u.lastName,
    role_name: u.rawRole || 'Academico',
    orcid: u.orcid || '',
    is_active: u.isActive
  }
}

const handleSaveEditUser = async () => {
  if (!editingUser.value) return
  savingEdit.value = true
  try {
    const admin = authService.getStoredUser()
    await authService.updateUser(editingUser.value.rawId, {
      name: editForm.value.name,
      last_name: editForm.value.last_name,
      role_name: editForm.value.role_name,
      orcid: editForm.value.orcid,
      is_active: editForm.value.is_active,
      admin_user_id: admin?.id
    })
    showToast(`Usuario ${editingUser.value.email} actualizado correctamente.`)
    editingUser.value = null
    await loadRealUsers()
  } catch (err: any) {
    showToast(`Error actualizando usuario: ${err?.response?.data?.detail || err.message || err}`, 'error')
  } finally {
    savingEdit.value = false
  }
}

const toggleRevoke = async (u: UserItem) => {
  processingId.value = u.rawId
  try {
    const targetState = !u.isActive
    await authService.toggleUserStatus(u.rawId, targetState)
    u.isActive = targetState
    u.status = targetState ? 'Activo' : 'Revocado'
    u.lastActive = targetState ? 'Reactivado hoy' : 'Acceso revocado por admin'
    showToast(
      targetState
        ? `Acceso reactivado para ${u.email}.`
        : `Permisos revocados para ${u.email}.`
    )
  } catch (err: any) {
    showToast(`Error al actualizar estado del usuario: ${err?.response?.data?.detail || err.message || err}`, 'error')
  } finally {
    processingId.value = null
  }
}

const handleCreateUser = async () => {
  if (!newUserName.value || !newUserEmail.value) return
  const cleanEmail = newUserEmail.value.trim().toLowerCase()
  if (!cleanEmail.endsWith('@usach.cl')) {
    showToast('Acceso restringido: El correo debe pertenecer al dominio institucional (@usach.cl).', 'error')
    return
  }
  try {
    await authService.createUser({
      name: newUserName.value,
      last_name: newUserLastName.value || 'USACH',
      email: cleanEmail,
      role_name: newUserRole.value,
      orcid: newUserOrcid.value.trim() || undefined
    })

    try {
      await auditService.recordAction({
        action: 'Crear Usuario',
        new_value: {
          name: newUserName.value,
          email: cleanEmail,
          role: newUserRole.value
        }
      })
    } catch {}

    isCreateModalOpen.value = false
    newUserName.value = ''
    newUserLastName.value = ''
    newUserEmail.value = ''
    newUserOrcid.value = ''
    showToast('Usuario registrado exitosamente en el sistema.')
    await loadRealUsers()
  } catch (err: any) {
    showToast(`Error registrando usuario: ${err?.response?.data?.detail || err.message || err}`, 'error')
  }
}
</script>
