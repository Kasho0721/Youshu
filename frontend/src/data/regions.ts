import regionData from './regions.json'

/** D20：省级行政区 → 地级行政区（GB/T 2260 口径，仅到市级）。 */
export interface RegionProvince {
  name: string
  cities: string[]
}

export const REGIONS: RegionProvince[] = regionData

/** 直辖市：省份与城市同名，region 只保存一份。 */
export const MUNICIPALITIES = new Set(['北京市', '天津市', '上海市', '重庆市'])

export function isMunicipality(province: string): boolean {
  return MUNICIPALITIES.has(province)
}

/** 把 "浙江省杭州市"/"上海市" 解析成省份与城市；无法匹配时返回空。 */
export function parseRegion(region: string): { province: string; city: string } | null {
  const text = (region || '').trim()
  if (!text) return null
  for (const province of REGIONS) {
    if (isMunicipality(province.name)) {
      if (text === province.name) return { province: province.name, city: province.name }
      continue
    }
    if (!text.startsWith(province.name)) continue
    const rest = text.slice(province.name.length)
    const city = province.cities.find((item) => item === rest)
    if (city) return { province: province.name, city }
  }
  return null
}

export function buildRegion(province: string, city: string): string {
  if (!province) return ''
  if (isMunicipality(province)) return province
  return city ? province + city : province
}
