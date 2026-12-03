import http from './http'

/** 报销人名单（GET/POST /api/employees）：同一企业内按「姓名 + 工号」区分，工号可空。 */
export interface Employee {
  id: number
  name: string
  employeeNo: string
}

type Raw = Record<string, unknown>

function normalizeEmployee(value: unknown): Employee {
  const raw = (value && typeof value === 'object' ? value : {}) as Raw
  const id = Number(raw.id)
  return {
    id: Number.isFinite(id) ? id : 0,
    name: typeof raw.name === 'string' ? raw.name : '',
    employeeNo: typeof raw.employee_no === 'string' ? raw.employee_no : '',
  }
}

/** 下拉与筛选 chip 统一的显示文字：张三（A001） */
export function employeeLabel(employee: Pick<Employee, 'name' | 'employeeNo'>): string {
  return employee.employeeNo ? employee.name + '（' + employee.employeeNo + '）' : employee.name
}

export async function listEmployees(): Promise<Employee[]> {
  const { data } = await http.get<unknown>('/employees')
  return Array.isArray(data) ? data.map(normalizeEmployee).filter((item) => item.id > 0) : []
}

export async function createEmployee(name: string, employeeNo: string): Promise<Employee> {
  const { data } = await http.post<unknown>('/employees', {
    name: name.trim(),
    employee_no: employeeNo.trim(),
  })
  return normalizeEmployee(data)
}
