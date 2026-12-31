import { decodeAbiParameters, hexToBytes, type Hex } from "viem"
import { hmacSha256Hex, sha256Hex } from "./crypto-lite"

const FULL_REPORT_ABI = [
  { type: "bytes32[3]", name: "reportContext" },
  { type: "bytes", name: "reportBlob" },
  { type: "bytes32[]", name: "rawRs" },
  { type: "bytes32[]", name: "rawSs" },
  { type: "bytes32", name: "rawVs" },
] as const

const V2_REPORT_ABI = [
  { type: "bytes32", name: "feedId" },
  { type: "uint32", name: "validFromTimestamp" },
  { type: "uint32", name: "observationsTimestamp" },
  { type: "uint192", name: "nativeFee" },
  { type: "uint192", name: "linkFee" },
  { type: "uint32", name: "expiresAt" },
  { type: "int192", name: "price" },
] as const

const E18 = 10n ** 18n

export function formatE18(value: bigint): string {
  const sign = value < 0n ? "-" : ""
  const absolute = value < 0n ? -value : value
  const whole = absolute / E18
  const fraction = (absolute % E18).toString().padStart(18, "0").replace(/0+$/, "")
  return `${sign}${whole}${fraction ? `.${fraction}` : ""}`
}

export function dataStreamsAuthHeaders(
  apiKey: string,
  apiSecret: string,
  method: string,
  url: string,
  timestampMs: number,
  body = "",
): Record<string, string> {
  // QuickJS/WASM has no URL global — strip origin manually.
  const pathWithQuery = url.replace(/^https?:\/\/[^/?#]+/i, "") || "/"
  const bodyHash = sha256Hex(body)
  const stringToSign = `${method} ${pathWithQuery} ${bodyHash} ${apiKey} ${timestampMs}`
  const signature = hmacSha256Hex(apiSecret, stringToSign)
  return {
    Authorization: apiKey,
    "X-Authorization-Timestamp": timestampMs.toString(),
    "X-Authorization-Signature-SHA256": signature,
  }
}

export function decodeV2TwapPrice(fullReportHex: string): {
  price: string
  observationsTimestamp: number
  validFromTimestamp: number
} {
  const hex = (fullReportHex.startsWith("0x") ? fullReportHex : `0x${fullReportHex}`) as Hex
  const decodedFull = decodeAbiParameters(FULL_REPORT_ABI, hexToBytes(hex))
  const reportBlob = decodedFull[1] as Hex
  const decodedV2 = decodeAbiParameters(V2_REPORT_ABI, hexToBytes(reportBlob))
  return {
    validFromTimestamp: Number(decodedV2[1]),
    observationsTimestamp: Number(decodedV2[2]),
    price: formatE18(decodedV2[6] as bigint),
  }
}
