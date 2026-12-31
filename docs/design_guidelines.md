# Design Guidelines: PolyMarket-Inspired Trading Platform

## Design Approach
**Design System:** Shadcn UI components with PolyMarket-style financial dashboard patterns
**Justification:** Utility-focused trading platform requiring data density, clarity, and professional presentation

## Layout Strategy

### Application Structure
- **Header:** Fixed navigation with search bar (takes 50% width on desktop), user profile, connect wallet button
- **Main Content:** Full-width container (max-w-7xl) with padding
- **No Hero Section:** This is a data-focused dashboard application
- **Multi-column Grids:** 
  - Stat cards: 4 columns on desktop (grid-cols-4), 2 on tablet, 1 on mobile
  - Position cards: 3 columns on desktop (grid-cols-3), 2 on tablet, 1 on mobile

### Spacing System
Use Tailwind units of **2, 3, 4, 6, 8, 12** for consistent rhythm
- Component padding: p-4 to p-6
- Section spacing: space-y-6 to space-y-8
- Card padding: p-4 or p-6
- Gap between grid items: gap-4 to gap-6

## Typography

### Font Hierarchy
- **Primary Font:** Inter or Geist Sans (modern, clean)
- **Monospace:** Geist Mono for numerical data (prices, percentages, P&L)

### Scale
- **Page Headers:** text-2xl md:text-3xl font-bold
- **Section Titles:** text-lg font-semibold
- **Card Titles:** text-base font-medium
- **Data Labels:** text-sm text-muted-foreground
- **Numerical Values:** text-base to text-lg font-mono font-medium
- **Small Text:** text-xs for timestamps, metadata

## Component Library

### Search Interface
- Large search input with autocomplete dropdown (w-full max-w-2xl)
- Search icon prefix, clear button suffix
- Dropdown shows trader suggestions with avatar, name, ID, stats preview

### Trader Profile Header
- Avatar (large, 64px or 80px)
- Name, username, verification badge
- Four stat cards in grid: Total Value, Biggest Win, Total Predictions, Win Rate
- Each stat card: large numerical value (text-2xl font-mono) with label underneath

### Positions Table
- Tabs component: "Active Positions" / "Closed Positions"
- Search filter bar above table
- Table columns: Market (with thumbnail), Outcome, Shares, Avg Price, Current Price, Value, P&L
- Sortable column headers
- Sticky table header on scroll

### Market Position Cards
- Card with border, rounded corners (rounded-lg)
- Market question as title (font-medium)
- Outcome badge (Yes/No with distinct styling)
- Grid layout for data points:
  - Shares held
  - Average price
  - Current price  
  - Total value
  - P&L with percentage (green for profit, red for loss)
- "View on PolyMarket" link button at bottom
- Hover: subtle border color change, slight shadow

### Order Book Component
- Two-column layout: Bids (left) | Asks (right)
- Header with "Order Book" title
- Each row: Price (font-mono) | Quantity | Total
- Visual depth indicator: background opacity based on order size
- Price colors: green for bids, red for asks

### Profit/Loss Chart
- Line chart showing trader performance over time
- X-axis: time periods, Y-axis: cumulative P&L
- Green line for positive, red for negative sections
- Grid lines for readability
- Tooltip on hover with exact values

## Visual Patterns

### Data Formatting
- Currency: $X,XXX.XX (font-mono)
- Percentages: +X.XX% or -X.XX% (green/red respectively)
- Share counts: X,XXX shares
- Dates: "2 hours ago" or "Jan 15, 2024"

### Status Indicators
- Profit: green text (emerald-600) with + prefix
- Loss: red text (red-600) with - prefix
- Neutral: gray text (muted-foreground)
- Badges: rounded-full px-3 py-1 text-xs font-medium

### Interactive States
- Links: underline on hover
- Cards: border-primary on hover
- Buttons: Follow shadcn button component states
- Tables: row background on hover (muted/50)

## Animations
**Minimal approach:**
- Skeleton loaders during data fetch
- Smooth transitions on hover (transition-colors)
- No page transitions or scroll animations

## Images
**No hero images** - this is a data dashboard application.
- **Trader Avatars:** 40px circles throughout, 64-80px on profile header
- **Market Thumbnails:** Small icons/logos in table rows (24px)
- All images use rounded corners appropriate to context

## Accessibility
- Proper ARIA labels on interactive elements
- Keyboard navigation for tables and cards
- Color is not sole indicator of profit/loss (use +/- symbols)
- Sufficient contrast ratios for all text on backgrounds