import { sql } from "drizzle-orm";
import { pgTable, text, varchar, integer, decimal, timestamp } from "drizzle-orm/pg-core";
import { createInsertSchema } from "drizzle-zod";
import { z } from "zod";

// Traders table
export const traders = pgTable("traders", {
  id: varchar("id").primaryKey(),
  name: text("name").notNull(),
  username: text("username").notNull().unique(),
  avatar: text("avatar"),
  joinedDate: text("joined_date").notNull(),
  views: integer("views").notNull().default(0),
  verified: integer("verified").notNull().default(0), // SQLite doesn't have boolean
  positionsValue: decimal("positions_value", { precision: 10, scale: 2 }).notNull(),
  biggestWin: decimal("biggest_win", { precision: 10, scale: 2 }).notNull(),
  totalPredictions: integer("total_predictions").notNull(),
  winRate: decimal("win_rate", { precision: 5, scale: 2 }).notNull(),
});

// Positions table
export const positions = pgTable("positions", {
  id: varchar("id").primaryKey(),
  traderId: varchar("trader_id").notNull().references(() => traders.id),
  market: text("market").notNull(),
  thumbnail: text("thumbnail"),
  outcome: text("outcome").notNull(), // "Yes" or "No"
  shares: decimal("shares", { precision: 10, scale: 2 }).notNull(),
  avgPrice: integer("avg_price").notNull(), // in cents
  currentPrice: integer("current_price").notNull(), // in cents
  value: decimal("value", { precision: 10, scale: 2 }).notNull(),
  profitLoss: decimal("profit_loss", { precision: 10, scale: 2 }).notNull(),
  profitLossPercent: decimal("profit_loss_percent", { precision: 10, scale: 2 }).notNull(),
  status: text("status").notNull(), // "active" or "closed"
  marketUrl: text("market_url").notNull(),
});

// Schemas and types
export const insertTraderSchema = createInsertSchema(traders);
export const insertPositionSchema = createInsertSchema(positions);

export type InsertTrader = z.infer<typeof insertTraderSchema>;
export type Trader = typeof traders.$inferSelect;
export type InsertPosition = z.infer<typeof insertPositionSchema>;
export type Position = typeof positions.$inferSelect;
