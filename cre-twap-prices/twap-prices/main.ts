/**
 * CRE entrypoint: pull Chainlink Data Streams BTC/USD TWAP 30s + 60s.
 *
 * Auth: DATA Streams username + HMAC secret via CRE secrets.
 * Decode: V2 report schema (price is TWAP for the feed's window, E18).
 */
import {
  consensusIdenticalAggregation,
  CronCapability,
  handler,
  HTTPClient,
  json,
  ok,
  Runner,
  type NodeRuntime,
  type Runtime,
} from "@chainlink/cre-sdk"
import { z } from "zod"
import { dataStreamsAuthHeaders, decodeV2TwapPrice } from "./data-streams"

export type TwapWindow = 30 | 60

export type FeedConfig = {
  windowSeconds: TwapWindow
  feedId: string
}

export type Config = {
  schedule: string
  symbol: string
  dataStreamsUrl: string
  feeds: FeedConfig[]
}

export type TwapObservation = {
  symbol: string
  windowSeconds: number
  value: string
  observedAtMs: number
  source: string
  feedId: string
}

const reportResponseSchema = z.object({
  report: z.object({
    feedID: z.string(),
    validFromTimestamp: z.union([z.number(), z.string()]),
    observationsTimestamp: z.union([z.number(), z.string()]),
    fullReport: z.string(),
  }),
})

const fetchLatestTwap = (
  nodeRuntime: NodeRuntime<Config>,
  apiKey: string,
  apiSecret: string,
  feedId: string,
  baseUrl: string,
  timestampMs: number,
): string => {
  const url = `${baseUrl.replace(/\/$/, "")}/api/v1/reports/latest?feedID=${feedId}`
  const headers = dataStreamsAuthHeaders(apiKey, apiSecret, "GET", url, timestampMs)
  const httpClient = new HTTPClient()
  const response = httpClient
    .sendRequest(nodeRuntime, {
      url,
      method: "GET",
      headers,
    })
    .result()

  if (!ok(response)) {
    throw new Error(`Data Streams HTTP ${response.statusCode} for feed ${feedId}`)
  }

  const parsed = reportResponseSchema.parse(json(response))
  const decoded = decodeV2TwapPrice(parsed.report.fullReport)
  // Encode as a single string for identical consensus across nodes.
  return JSON.stringify({
    value: decoded.price,
    observedAtMs: decoded.observationsTimestamp * 1000,
    feedId,
  })
}

export const onCronTrigger = (runtime: Runtime<Config>): string => {
  const { symbol, dataStreamsUrl, feeds } = runtime.config
  const apiKey = runtime.getSecret({ id: "DS_USERNAME" }).result().value
  const apiSecret = runtime.getSecret({ id: "DS_HMAC_SECRET" }).result().value
  const timestampMs = runtime.now().getTime()

  const observations: TwapObservation[] = []

  for (const feed of feeds) {
    if (!feed.feedId) {
      throw new Error(`Missing feedId for window ${feed.windowSeconds}s`)
    }

    const encoded = runtime
      .runInNodeMode(fetchLatestTwap, consensusIdenticalAggregation<string>())(
        apiKey,
        apiSecret,
        feed.feedId,
        dataStreamsUrl,
        timestampMs,
      )
      .result()

    const body = z
      .object({
        value: z.string(),
        observedAtMs: z.number(),
        feedId: z.string(),
      })
      .parse(JSON.parse(encoded))

    const observation: TwapObservation = {
      symbol,
      windowSeconds: feed.windowSeconds,
      value: body.value,
      observedAtMs: body.observedAtMs,
      source: "chainlink-data-streams-v2-twap",
      feedId: body.feedId,
    }
    observations.push(observation)
    runtime.log(
      `TWAP ${symbol} window=${feed.windowSeconds}s value=${observation.value} observedAtMs=${observation.observedAtMs} source=${observation.source}`,
    )
  }

  return JSON.stringify({
    symbol,
    priceSource: "chainlink-data-streams",
    observations,
  })
}

export const initWorkflow = (config: Config) => {
  const cron = new CronCapability()
  return [handler(cron.trigger({ schedule: config.schedule }), onCronTrigger)]
}

export async function main() {
  const runner = await Runner.newRunner<Config>()
  await runner.run(initWorkflow)
}
