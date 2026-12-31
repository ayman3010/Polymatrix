import * as React from "react"
import * as TabsPrimitive from "@radix-ui/react-tabs"
import { motion, useReducedMotion } from "framer-motion"

import { cn } from "@/lib/classNames"
import { haptic } from "@/lib/native"
import { SPRING_LAYOUT } from "@/components/beui/ease"

// The selected value and a shared layout id, so the active pill can glide
// between triggers (beUI segment tabs style, desktop only).
const TabsState = React.createContext<{ value: string; layoutId: string } | null>(null)

const Tabs = React.forwardRef<
  React.ElementRef<typeof TabsPrimitive.Root>,
  React.ComponentPropsWithoutRef<typeof TabsPrimitive.Root>
>(({ value, defaultValue, onValueChange, ...props }, ref) => {
  const [inner, setInner] = React.useState(defaultValue ?? "")
  const current = value ?? inner
  const layoutId = React.useId()
  return (
    <TabsState.Provider value={{ value: current, layoutId }}>
      <TabsPrimitive.Root
        ref={ref}
        value={current}
        onValueChange={(next) => {
          setInner(next)
          onValueChange?.(next)
        }}
        {...props}
      />
    </TabsState.Provider>
  )
})
Tabs.displayName = TabsPrimitive.Root.displayName

const TabsList = React.forwardRef<
  React.ElementRef<typeof TabsPrimitive.List>,
  React.ComponentPropsWithoutRef<typeof TabsPrimitive.List>
>(({ className, ...props }, ref) => (
  <TabsPrimitive.List
    ref={ref}
    className={cn(
      "inline-flex h-9 max-w-full items-center justify-center rounded-lg border border-border/70 bg-card p-0.5 text-muted-foreground max-sm:h-12 max-sm:border-x-0 max-sm:border-t-0 max-sm:w-full max-sm:justify-start max-sm:overflow-x-auto max-sm:[scrollbar-width:none] max-sm:rounded-none max-sm:bg-transparent max-sm:p-0 max-sm:border-b max-sm:border-border",
      className
    )}
    {...props}
  />
))
TabsList.displayName = TabsPrimitive.List.displayName

const TabsTrigger = React.forwardRef<
  React.ElementRef<typeof TabsPrimitive.Trigger>,
  React.ComponentPropsWithoutRef<typeof TabsPrimitive.Trigger>
>(({ className, onClick, children, ...props }, ref) => {
  const state = React.useContext(TabsState)
  const reduce = useReducedMotion()
  const active = state?.value === props.value
  return (
  <TabsPrimitive.Trigger
    ref={ref}
    onClick={(event) => {
      haptic()
      onClick?.(event)
    }}
    className={cn(
      "relative isolate inline-flex h-full items-center justify-center whitespace-nowrap rounded-md px-3 text-sm font-medium ring-offset-background transition-colors hover:text-foreground focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring focus-visible:ring-offset-2 disabled:pointer-events-none disabled:opacity-50 data-[state=active]:text-foreground sm:data-[state=active]:text-primary-foreground max-sm:relative max-sm:h-full max-sm:flex-1 max-sm:rounded-none max-sm:px-4 max-sm:text-[15px] max-sm:data-[state=active]:bg-transparent max-sm:data-[state=active]:shadow-none max-sm:data-[state=active]:font-bold max-sm:data-[state=active]:after:absolute max-sm:data-[state=active]:after:bottom-0 max-sm:data-[state=active]:after:left-1/2 max-sm:data-[state=active]:after:h-1 max-sm:data-[state=active]:after:w-12 max-sm:data-[state=active]:after:-translate-x-1/2 max-sm:data-[state=active]:after:rounded-full max-sm:data-[state=active]:after:bg-primary",
      className
    )}
    {...props}
  >
    {active && state ? (
      <motion.span
        layoutId={state.layoutId}
        transition={reduce ? { duration: 0 } : SPRING_LAYOUT}
        className="absolute inset-0 -z-10 rounded-md bg-primary max-sm:hidden"
        aria-hidden="true"
      />
    ) : null}
    {children}
  </TabsPrimitive.Trigger>
  )
})
TabsTrigger.displayName = TabsPrimitive.Trigger.displayName

const TabsContent = React.forwardRef<
  React.ElementRef<typeof TabsPrimitive.Content>,
  React.ComponentPropsWithoutRef<typeof TabsPrimitive.Content>
>(({ className, ...props }, ref) => (
  <TabsPrimitive.Content
    ref={ref}
    className={cn(
      "mt-2 ring-offset-background focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring focus-visible:ring-offset-2",
      className
    )}
    {...props}
  />
))
TabsContent.displayName = TabsPrimitive.Content.displayName

export { Tabs, TabsList, TabsTrigger, TabsContent }
