import { useState, useEffect, useCallback, useRef, type ReactNode } from "react"
import { Button } from "./button"
import { Input } from "./input"
import { cn } from "@/shared/utils/cn"
import {
  Dialog,
  DialogContent,
  DialogDescription,
  DialogFooter,
  DialogHeader,
  DialogTitle,
} from "./dialog"
import {
  Select,
  SelectContent,
  SelectItem,
  SelectTrigger,
  SelectValue,
} from "./select"
import {
  Popover,
  PopoverContent,
  PopoverTrigger,
} from "./popover"
import * as L from "lucide-react"

const COLOR_PRESETS = [
  "#065F46", "#3B82F6", "#10B981", "#F59E0B", "#EF4444", "#8B5CF6",
  "#EC4899", "#06B6D4", "#84CC16", "#F97316", "#6B7280", "#1D4ED8",
]

const ICON_LIST = [
  "Building2","Briefcase","Building","Hospital","School","Factory",
  "Store","Warehouse","Landmark","Hotel","Home","BriefcaseBusiness",
  "Users","User","UserCog","UserCheck","UserPlus","UsersRound","UserRound",
  "IdCard","Contact","GraduationCap","Target","Award","Shield","ShieldCheck",
  "Verified","BadgeCheck","CheckCircle","Medal","Trophy","Crown","Gem","Star",
  "ChartBar","ChartLine","ChartPie","BarChart3","TrendingUp","TrendingDown",
  "Activity","PieChart","Percent","FileText","FileCheck","FileCode",
  "FileBarChart","Folder","FolderOpen","Archive","Notebook","BookOpen",
  "Clipboard","Mail","Phone","MessageSquare","Bell","BellRing","Send",
  "Megaphone","Radio","Globe","MapPin","Navigation","Compass","Link",
  "Share2","Search","Settings","Wrench","Cog","Key","Lock","Eye",
  "Edit","Trash2","Copy","Plus","Save","RefreshCw","Upload",
  "DollarSign","CreditCard","Wallet","Receipt","Package","Truck","Box","Tag",
  "Drill","Anvil","Sparkles","Droplets","Boxes","Scissors","Container",
  "Flame","Sparkle","Hammer","Droplet","BoxSelect","PackageOpen",
  "PackageCheck","PackagePlus","PackageMinus","PackageSearch","PackageX",
  "Fan","FlaskConical","Beaker","TestTube","Construction","PenTool","Pickaxe",
  "SprayCan","Layers","LetterO","LetterSh","BetweenHorizontalStart",
]

// Custom letter icon components
function LetterO({ className, style }: { className?: string; style?: React.CSSProperties }) {
  return (
    <svg className={className} style={style} viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="2.5">
      <ellipse cx="12" cy="12" rx="10" ry="7" />
    </svg>
  )
}

function LetterSh({ className, style }: { className?: string; style?: React.CSSProperties }) {
  return (
    <svg className={className} style={style} viewBox="0 0 24 24" fill="currentColor">
      <text x="12" y="19" textAnchor="middle" fontSize="22" fontFamily="sans-serif" fontWeight="bold">Ш</text>
    </svg>
  )
}

const LUCIDE = L as unknown as Record<string, React.ComponentType<{ className?: string; style?: React.CSSProperties }>>
const CUSTOM_ICONS: Record<string, React.ComponentType<{ className?: string; style?: React.CSSProperties }>> = {
  LetterO,
  LetterSh,
}

export function renderIcon(name: string, className = "h-4 w-4", style?: React.CSSProperties): ReactNode | null {
  const Icon = CUSTOM_ICONS[name] || LUCIDE[name]
  return Icon ? <Icon className={className} style={style} /> : null
}

/* ───────── ColorPicker ───────── */

function isValidHex(v: string): boolean {
  return /^#[0-9A-Fa-f]{6}$/.test(v)
}

function ColorPicker({
  value,
  onChange,
  compact = false,
  disabled = false,
}: {
  value: string
  onChange: (v: string) => void
  compact?: boolean
  disabled?: boolean
}) {
  const colorInputRef = useRef<HTMLInputElement>(null)

  const openNativePicker = () => {
    if (disabled) return
    colorInputRef.current?.click()
  }

  if (compact) {
    return (
      <div className="flex items-center gap-1.5 h-10">
        <Popover>
          <PopoverTrigger asChild>
            <button
              type="button"
              disabled={disabled}
              className={cn(
                "size-10 shrink-0 rounded-md border shadow-xs transition-transform",
                disabled ? "cursor-not-allowed opacity-60" : "cursor-pointer hover:scale-105 active:scale-95"
              )}
              style={{ backgroundColor: value }}
            />
          </PopoverTrigger>
          {!disabled && (
            <PopoverContent className="w-auto" align="start">
              <div className="grid grid-cols-4 gap-1.5">
                {COLOR_PRESETS.map((c) => (
                  <button
                    key={c}
                    type="button"
                    className={`size-8 rounded-md cursor-pointer transition-all hover:scale-110 ${
                      value === c ? "ring-2 ring-foreground ring-offset-2" : ""
                    }`}
                    style={{ backgroundColor: c }}
                    onClick={() => onChange(c)}
                    title={c}
                  />
                ))}
              </div>
            </PopoverContent>
          )}
        </Popover>

        <label
          className={cn(
            "relative shrink-0 flex items-center gap-1 px-2 h-10 rounded-md border text-[12px] font-medium transition-colors whitespace-nowrap",
            disabled ? "cursor-not-allowed opacity-50" : "cursor-pointer hover:bg-accent"
          )}
        >
          <input
            ref={colorInputRef}
            type="color"
            disabled={disabled}
            value={isValidHex(value) ? value : "#000000"}
            onChange={(e) => onChange(e.target.value)}
            className="absolute inset-0 opacity-0 cursor-pointer disabled:cursor-not-allowed"
          />
          <svg className="size-3 shrink-0" viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="2" strokeLinecap="round" strokeLinejoin="round">
            <circle cx="13.5" cy="6.5" r="2.5" />
            <path d="M17.5 10.5c2.5 0 4.5 2 4.5 4.5 0 3.5-3.5 7-8 7-1.5 0-3-.5-4-1.5L4 14l3-3 2.5 2.5c.5-1 1.5-2 2.5-3.5" />
            <path d="M2 20l4-4" />
          </svg>
          Свой цвет
        </label>
      </div>
    )
  }

  return (
    <div className="space-y-2.5">
      <div className="flex items-center gap-1.5">
        <Popover>
          <PopoverTrigger asChild>
            <button
              type="button"
              disabled={disabled}
              className={cn(
                "size-8 shrink-0 rounded-md border shadow-xs transition-transform",
                disabled ? "cursor-not-allowed opacity-60" : "cursor-pointer hover:scale-105 active:scale-95"
              )}
              style={{ backgroundColor: value }}
            />
          </PopoverTrigger>
          {!disabled && (
            <PopoverContent className="w-auto" align="start">
              <div className="grid grid-cols-4 gap-1.5">
                {COLOR_PRESETS.map((c) => (
                  <button
                    key={c}
                    type="button"
                    className={`size-8 rounded-md cursor-pointer transition-all hover:scale-110 ${
                      value === c ? "ring-2 ring-foreground ring-offset-2" : ""
                    }`}
                    style={{ backgroundColor: c }}
                    onClick={() => onChange(c)}
                    title={c}
                  />
                ))}
              </div>
            </PopoverContent>
          )}
        </Popover>

        <span className="font-mono text-xs text-muted-foreground shrink-0">{isValidHex(value) ? value.toUpperCase() : value}</span>

        <button
          type="button"
          disabled={disabled}
          onClick={openNativePicker}
          className={cn(
            "shrink-0 flex items-center gap-1 px-2 py-1 rounded-md border text-[12px] font-medium transition-colors whitespace-nowrap",
            disabled ? "cursor-not-allowed opacity-50" : "cursor-pointer hover:bg-accent",
            !COLOR_PRESETS.includes(value) && !disabled ? "ring-2 ring-foreground ring-offset-1" : ""
          )}
        >
          <svg className="size-3 shrink-0" viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="2" strokeLinecap="round" strokeLinejoin="round">
            <circle cx="13.5" cy="6.5" r="2.5" />
            <path d="M17.5 10.5c2.5 0 4.5 2 4.5 4.5 0 3.5-3.5 7-8 7-1.5 0-3-.5-4-1.5L4 14l3-3 2.5 2.5c.5-1 1.5-2 2.5-3.5" />
            <path d="M2 20l4-4" />
          </svg>
          Свой цвет
        </button>

        <input
          ref={colorInputRef}
          type="color"
          disabled={disabled}
          value={isValidHex(value) ? value : "#000000"}
          onChange={(e) => onChange(e.target.value)}
          className="sr-only"
        />
      </div>

      <div>
        <div className="text-[11px] text-muted-foreground mb-1.5">Быстрый выбор</div>
        <div className="grid grid-cols-4 gap-1.5">
          {COLOR_PRESETS.map((c) => (
            <button
              key={c}
              type="button"
              disabled={disabled}
              className={cn(
                "h-7 rounded-md transition-all",
                disabled ? "cursor-not-allowed opacity-60" : "cursor-pointer hover:scale-105",
                value === c && !disabled ? "ring-2 ring-foreground ring-offset-1" : "ring-1 ring-border"
              )}
              style={{ backgroundColor: c }}
              onClick={() => onChange(c)}
              title={c}
            />
          ))}
        </div>
      </div>
    </div>
  )
}

/* ───────── IconColorPicker ───────── */

function IconColorPicker({
  iconValue,
  colorValue,
  onIconChange,
  onColorChange,
  disabled = false,
}: {
  iconValue: string
  colorValue: string
  onIconChange: (v: string) => void
  onColorChange: (v: string) => void
  disabled?: boolean
}) {
  const [allOpen, setAllOpen] = useState(false)
  const preview = ICON_LIST.slice(0, 12)

  return (
    <div className="flex gap-4">
      <div className="space-y-2">
        <div className="text-xs text-muted-foreground h-4">Иконка</div>
        <div className="flex items-center gap-2 text-sm">
          {iconValue ? (
            <>
              <span style={{ color: colorValue }}>{renderIcon(iconValue)}</span>
              <span className="text-muted-foreground">{iconValue}</span>
              {!disabled && (
                <button
                  type="button"
                  className="p-0.5 rounded-sm hover:bg-destructive/20 text-muted-foreground hover:text-destructive transition-colors"
                  onClick={() => onIconChange("")}
                  title="Убрать иконку"
                >
                  <svg className="size-3.5" viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="2" strokeLinecap="round" strokeLinejoin="round">
                    <line x1="18" y1="6" x2="6" y2="18" />
                    <line x1="6" y1="6" x2="18" y2="18" />
                  </svg>
                </button>
              )}
            </>
          ) : (
            <>
              <span
                className="inline-block size-5 rounded-full bg-current"
                style={{ color: colorValue }}
              />
              <span className="text-muted-foreground text-xs">Без иконки</span>
            </>
          )}
        </div>
        <div className="grid grid-cols-4 gap-1.5">
          {preview.map((name) => (
            <button
              key={name}
              type="button"
              disabled={disabled}
              className={cn(
                "flex items-center justify-center size-9 rounded-md transition-all",
                disabled ? "cursor-not-allowed opacity-50" : "hover:bg-accent cursor-pointer",
                iconValue === name ? "ring-2 ring-primary bg-accent" : "text-muted-foreground"
              )}
              onClick={() => onIconChange(name)}
              title={name}
            >
              {renderIcon(name)}
            </button>
          ))}
          {!disabled && (
            <div className="col-span-4 flex justify-center pt-0.5">
              <Popover open={allOpen} onOpenChange={setAllOpen}>
                <PopoverTrigger asChild>
                  <button
                    type="button"
                    className="flex items-center gap-1.5 px-3 py-1.5 rounded-md border text-xs text-muted-foreground hover:bg-accent hover:text-foreground transition-colors cursor-pointer"
                  >
                    <span>Все иконки</span>
                    <span className="font-mono text-[10px]">({ICON_LIST.length})</span>
                  </button>
                </PopoverTrigger>
                <PopoverContent className="w-[620px]" align="center">
                  <h4 className="text-sm font-semibold mb-2">Все иконки</h4>
                  <div className="grid grid-cols-12 gap-1 rounded-md p-1">
                    {ICON_LIST.map((name) => (
                      <button
                        key={name}
                        type="button"
                        className={`flex items-center justify-center size-9 rounded-md transition-all hover:bg-accent ${
                          iconValue === name ? "ring-2 ring-primary bg-accent" : "text-muted-foreground"
                        }`}
                        onClick={() => { onIconChange(name); setAllOpen(false) }}
                        title={name}
                      >
                        {renderIcon(name)}
                      </button>
                    ))}
                  </div>
                </PopoverContent>
              </Popover>
            </div>
          )}
        </div>
      </div>

      <div className="flex-1">
        <div className="text-xs text-muted-foreground mb-2 h-4">Цвет иконки</div>
        <ColorPicker value={colorValue} onChange={onColorChange} disabled={disabled} />
      </div>
    </div>
  )
}

/* ───────── EntityDialog ───────── */

export interface EntityDialogField {
  type: "text" | "number" | "color" | "icon" | "select" | "checkbox" | "custom"
  label: string
  placeholder?: string
  required?: boolean
  min?: number
  rowGroup?: string
  testId?: string
  options?: { value: string; label: string }[]
  render?: (ctx: {
    value: unknown
    onChange: (v: unknown) => void
    id: string
    hasError: boolean
    inputClasses: string
    disabled?: boolean
  }) => ReactNode
}

export interface EntityDialogProps {
  fields: Record<string, EntityDialogField>
  open: boolean
  onOpenChange: (open: boolean) => void
  mode: "add" | "edit"
  initialValues: Record<string, unknown>
  onSave: (values: Record<string, unknown>) => void | Promise<void>
  onDelete?: () => void
  addTitle: string
  editTitle: string
  addDescription: string
  editDescription: string
  addLabel: string
  saveLabel: string
  dialogWidth?: string
  readOnly?: boolean
}

export function EntityDialog({
  fields,
  open,
  onOpenChange,
  mode,
  initialValues,
  onSave,
  onDelete,
  addTitle,
  editTitle,
  addDescription,
  editDescription,
  addLabel,
  saveLabel,
  dialogWidth,
  readOnly = false,
}: EntityDialogProps) {
  const [values, setValues] = useState<Record<string, unknown>>({})
  const [errors, setErrors] = useState<Record<string, string>>({})
  const [isSaving, setIsSaving] = useState(false)

  const fieldsKey = JSON.stringify(fields)
  const initialValuesKey = JSON.stringify(initialValues)

  useEffect(() => {
    if (!open) return
    setErrors({})
    if (mode === "edit") {
      setValues({ ...initialValues })
    } else {
      const defaults: Record<string, unknown> = {}
      for (const key in fields) {
        const f = fields[key]
        if (f.type === "number") defaults[key] = f.min ?? 1
        else if (f.type === "select") defaults[key] = f.options?.[0]?.value ?? ""
        else if (f.type === "color") defaults[key] = COLOR_PRESETS[Math.floor(Math.random() * COLOR_PRESETS.length)]
        else if (f.type === "checkbox") defaults[key] = initialValues[key] ?? false
        else if (f.type === "custom") defaults[key] = initialValues[key] ?? null
        else defaults[key] = initialValues[key] ?? ""
      }
      setValues(defaults)
    }
  }, [open, mode, initialValuesKey, fieldsKey])

  const setValue = useCallback((key: string, value: unknown) => {
    if (readOnly) return
    setValues((prev) => ({ ...prev, [key]: value }))
    setErrors((prev) => {
      const next = { ...prev }
      delete next[key]
      return next
    })
  }, [readOnly])

  const validate = (): boolean => {
    const next: Record<string, string> = {}
    for (const [key, field] of Object.entries(fields)) {
      if (field.required && !values[key]) {
        next[key] = `${field.label} обязательно`
      }
    }
    setErrors(next)
    return Object.keys(next).length === 0
  }

  const handleSave = () => {
    if (readOnly || !validate() || isSaving) return
    setIsSaving(true)
    const result = onSave(values)
    if (result && typeof (result as Promise<void>).then === 'function') {
      (result as Promise<void>).finally(() => setIsSaving(false))
    } else {
      setIsSaving(false)
    }
  }

  const handleKeyDown = (e: React.KeyboardEvent) => {
    // Enter во время набора через IME — подтверждение композиции, а не
    // отправка формы: без выхода диалог сохранялся на каждом иероглифе.
    if (e.nativeEvent.isComposing || e.keyCode === 229) return
    if (e.key === "Enter" && !e.shiftKey) {
      e.preventDefault()
      if (!isSaving && !readOnly) handleSave()
    }
  }

  const getFieldId = (key: string) => `entity-dialog-field-${key}`

  const renderField = (key: string, field: EntityDialogField, val: unknown, compact = false) => {
    const hasError = !!errors[key]

    const inputClasses = hasError ? "border-destructive focus-visible:ring-destructive" : ""
    const inputId = getFieldId(key)

    if (field.type === "text") {
      return (
        <Input
          id={inputId}
          value={val as string}
          placeholder={field.placeholder ?? ""}
          className={cn("h-10", inputClasses)}
          onChange={(e) => setValue(key, e.target.value)}
          data-testid={field.testId}
          disabled={readOnly}
        />
      )
    }

    if (field.type === "custom" && field.render) {
      return field.render({
        value: val,
        onChange: (v) => setValue(key, v),
        id: inputId,
        hasError,
        inputClasses,
        disabled: readOnly,
      })
    }

    if (field.type === "select") {
      const selectValue = (val as string) || field.options?.[0]?.value || ""
      return (
        <Select
          value={selectValue}
          onValueChange={(v) => setValue(key, v)}
          disabled={readOnly}
        >
          <SelectTrigger id={inputId} className={cn("h-10 w-full", inputClasses)}>
            <SelectValue placeholder={field.placeholder ?? "Выберите значение"} />
          </SelectTrigger>
          <SelectContent>
            {field.options?.map((o) => (
              <SelectItem key={o.value} value={o.value}>{o.label}</SelectItem>
            ))}
          </SelectContent>
        </Select>
      )
    }

    if (field.type === "number") {
      const min = field.min ?? 0
      return (
        <Input
          id={inputId}
          type="number"
          value={val as number}
          className={inputClasses}
          onChange={(e) => {
            const parsed = parseInt(e.target.value, 10)
            setValue(key, isNaN(parsed) ? min : parsed)
          }}
          min={min}
          disabled={readOnly}
        />
      )
    }

    if (field.type === "checkbox") {
      const checked = Boolean(val)
      return (
        <button
          type="button"
          id={inputId}
          disabled={readOnly}
          onClick={() => setValue(key, !checked)}
          className={cn(
            "inline-flex items-center justify-center h-10 w-10 rounded-md border transition-all",
            readOnly ? "cursor-not-allowed opacity-60" : "cursor-pointer",
            checked
              ? "bg-yellow-100 border-yellow-300 text-yellow-700 hover:bg-yellow-200"
              : "bg-background border-input text-muted-foreground/40 hover:bg-accent"
          )}
        >
          <span className="text-base leading-none">★</span>
        </button>
      )
    }

    if (field.type === "color") {
      return <ColorPicker value={(val as string) ?? "#000000"} onChange={(v) => setValue(key, v)} compact={compact} disabled={readOnly} />
    }

    if (field.type === "icon") {
      const iconKey = Object.keys(fields).find((k) => fields[k].type === "icon")
      const colorKey = Object.keys(fields).find((k) => fields[k].type === "color")
      const hasIconColorPair = !!(iconKey && colorKey)

      if (hasIconColorPair) {
        return (
          <IconColorPicker
            iconValue={values[iconKey!] as string}
            colorValue={values[colorKey!] as string}
            onIconChange={(v) => setValue(iconKey!, v)}
            onColorChange={(v) => setValue(colorKey!, v)}
            disabled={readOnly}
          />
        )
      }

      return (
        <div className="grid grid-cols-6 gap-1.5 max-h-40 overflow-auto rounded-md border p-2">
          {ICON_LIST.map((name) => (
            <button
              key={name}
              type="button"
              disabled={readOnly}
              className={cn(
                "flex items-center justify-center size-8 rounded-md transition-all",
                readOnly ? "cursor-not-allowed opacity-50" : "hover:bg-accent cursor-pointer",
                val === name ? "ring-2 ring-primary bg-accent" : "text-muted-foreground"
              )}
              onClick={() => setValue(key, name)}
              title={name}
            >
              {renderIcon(name)}
            </button>
          ))}
        </div>
      )
    }

    return null
  }

  const renderFields = () => {
    const iconKey = Object.keys(fields).find((k) => fields[k].type === "icon")
    const colorKey = Object.keys(fields).find((k) => fields[k].type === "color")
    const hasIconColorPair = !!(iconKey && colorKey)

    const entries = Object.entries(fields)
    const rendered = new Set<string>()
    const result: React.ReactNode[] = []

    for (const [key, field] of entries) {
      if (rendered.has(key)) continue
      if (hasIconColorPair && key === colorKey) continue

      const val = values[key] ?? ""

      if (field.rowGroup) {
        const groupFields = entries.filter(([, f]) => f.rowGroup === field.rowGroup)
        groupFields.forEach(([k]) => rendered.add(k))

        result.push(
          <div key={key} className="flex gap-3 items-end">
            {groupFields.map(([gk, gf]) => {
              const gv = values[gk] ?? ""
              const hasError = !!errors[gk]
              return (
                <div key={gk} className={gf.type === "checkbox" ? "ml-auto flex items-end" : "flex-1"}>
                  {gf.type !== "checkbox" && (
                    <label htmlFor={getFieldId(gk)} className="text-sm font-medium">{gf.label}</label>
                  )}
                  <div className={gf.type === "checkbox" ? "" : "mt-1"}>
                    {renderField(gk, gf, gv, true)}
                  </div>
                  {hasError && (
                    <p className="text-xs text-destructive mt-1">{errors[gk]}</p>
                  )}
                </div>
              )
            })}
          </div>
        )
      } else {
        rendered.add(key)
        result.push(
          <div key={key}>
            {!(field.type === "icon" && hasIconColorPair) && !(field.type === "checkbox") && (
              <label htmlFor={getFieldId(key)} className="text-sm font-medium">{field.label}</label>
            )}
            <div className="mt-1">
              {renderField(key, field, val)}
            </div>
            {errors[key] && (
              <p className="text-xs text-destructive mt-1">{errors[key]}</p>
            )}
          </div>
        )
      }
    }
    return result
  }

  return (
    <Dialog open={open} onOpenChange={onOpenChange}>
      <DialogContent className={dialogWidth ? dialogWidth : "sm:max-w-[420px]"} onKeyDown={handleKeyDown}>
        <DialogHeader>
          <DialogTitle>{mode === "add" ? addTitle : editTitle}</DialogTitle>
          <DialogDescription>
            {mode === "add" ? addDescription : editDescription}
          </DialogDescription>
        </DialogHeader>

        <div className="space-y-3">
          {renderFields()}
        </div>

        <DialogFooter className="sm:justify-between">
          {mode === "edit" && onDelete && !readOnly && (
            <Button variant="destructive" onClick={onDelete} disabled={isSaving}>
              Удалить
            </Button>
          )}
          <div className="ml-auto flex gap-2">
            <Button variant="outline" onClick={() => onOpenChange(false)} disabled={isSaving}>
              {readOnly ? "Закрыть" : "Отмена"}
            </Button>
            {!readOnly && (
              <Button onClick={handleSave} disabled={isSaving}>
                {isSaving ? (
                  <>
                    <L.Loader2 className="mr-2 size-4 animate-spin" />
                    Сохранение...
                  </>
                ) : (
                  <>{mode === "add" ? addLabel : saveLabel}</>
                )}
              </Button>
            )}
          </div>
        </DialogFooter>
      </DialogContent>
    </Dialog>
  )
}
