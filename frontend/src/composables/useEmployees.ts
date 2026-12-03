import { ref } from 'vue'

import { createEmployee, listEmployees } from '../api/employees'
import type { Employee } from '../api/employees'

/**
 * 报销人名单的页面级缓存：上传区、复核表单、手动记账、台账筛选、设置页共用同一份列表，
 * 任何地方新增后其它下拉立即可见。
 */
const employees = ref<Employee[]>([])
const loaded = ref(false)
let pending: Promise<void> | null = null

function sortEmployees(list: Employee[]): Employee[] {
  return [...list].sort(
    (a, b) => a.name.localeCompare(b.name, 'zh-CN') || a.employeeNo.localeCompare(b.employeeNo),
  )
}

export function useEmployees() {
  async function load(force = false): Promise<void> {
    if (loaded.value && !force) return
    if (pending) return pending
    pending = (async () => {
      try {
        employees.value = sortEmployees(await listEmployees())
        loaded.value = true
      } finally {
        pending = null
      }
    })()
    return pending
  }

  async function add(name: string, employeeNo: string): Promise<Employee> {
    const created = await createEmployee(name, employeeNo)
    employees.value = sortEmployees([...employees.value, created])
    return created
  }

  function find(id: number | null | undefined): Employee | null {
    if (id === null || id === undefined) return null
    return employees.value.find((item) => item.id === id) ?? null
  }

  return { employees, loaded, load, add, find }
}
