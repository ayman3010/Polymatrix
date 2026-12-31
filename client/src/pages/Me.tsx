import { useEffect, useState } from "react";
import { Card, CardContent, CardHeader, CardTitle } from "@/components/ui/card";
import { useQuery } from "@tanstack/react-query";
import apiClient from "@/lib/apiClient";
import { AUTH_CHANGED_EVENT } from "@/lib/authSession";
import FutureOrdersTable from "@/components/FutureOrdersTable";
import Navbar from "@/components/Navbar";
import LoginRequired from "@/components/LoginRequired";
import { Skeleton } from "@/components/ui/skeleton";
import { Avatar, AvatarFallback, AvatarImage } from "@/components/ui/avatar";
import { avatarInitials } from "@/lib/avatar";

export default function Me() {
  const [isAuthenticated, setIsAuthenticated] = useState(false);
  const [authChecked, setAuthChecked] = useState(false);
  const [user, setUser] = useState<any>(null);

  useEffect(() => {
    const readSession = () => {
      const token = localStorage.getItem("access_token");
      const walletAddress = localStorage.getItem("wallet_address");
      setAuthChecked(true);
      setIsAuthenticated(!!token);
      setUser(token && walletAddress ? { wallet_address: walletAddress } : null);
    };
    readSession();
    window.addEventListener(AUTH_CHANGED_EVENT, readSession);
    return () => window.removeEventListener(AUTH_CHANGED_EVENT, readSession);
  }, []);

  const { data: userData, isLoading: userLoading } = useQuery({
    queryKey: ["currentUser"],
    queryFn: async () => {
      const token = localStorage.getItem("access_token");
      if (!token) throw new Error("Not authenticated");
      return apiClient.getCurrentUser(token);
    },
    enabled: isAuthenticated,
    retry: false,
  });

  const walletForBalance =
    userData?.wallet_address ??
    (typeof localStorage !== "undefined" ? localStorage.getItem("wallet_address") : null) ??
    user?.wallet_address;

  const { data: balanceData, isLoading: balanceLoading } = useQuery({
    queryKey: ["usdcBalance", walletForBalance],
    queryFn: () => apiClient.getTraderBalance(walletForBalance!),
    enabled: isAuthenticated && !!walletForBalance,
    refetchInterval: 60_000,
  });

  // The Polymarket profile lives on the proxy wallet (profile_wallet from /me) when there is one.
  const profileWallet =
    userData?.profile_wallet ??
    (typeof localStorage !== "undefined" ? localStorage.getItem("profile_wallet") : null) ??
    walletForBalance;
  const { data: publicProfile } = useQuery({
    queryKey: ["publicProfile", profileWallet],
    queryFn: () => apiClient.getPublicProfile(profileWallet!),
    enabled: isAuthenticated && !!profileWallet,
    staleTime: 5 * 60 * 1000,
    retry: false,
  });

  if (!isAuthenticated) {
    if (!authChecked) return null;
    return (
      <div className="min-h-screen bg-background text-foreground">
        <Navbar />
        <LoginRequired title="Log in to see your account" />
      </div>
    );
  }

  return (
    <div className="min-h-screen bg-background text-foreground">
      <Navbar />
      <div className="max-w-7xl mx-auto px-3 pt-3 pb-4 sm:px-6 space-y-4 [&>h1:first-child+*]:!mt-0">
        <h1 className="sr-only">My Account</h1>

        {/* User info card */}
        <Card>
          <CardHeader>
            <CardTitle>User Information</CardTitle>
          </CardHeader>
          <CardContent>
            {userLoading ? (
              <div className="space-y-4">
                <Skeleton className="h-16 w-full" />
                <Skeleton className="h-8 w-48" />
              </div>
            ) : (
              <div className="space-y-4">
                {user?.wallet_address && (
                  <div className="flex items-center gap-4">
                    <Avatar className="h-12 w-12">
                      <AvatarImage src={publicProfile?.avatar || undefined} alt={publicProfile?.name || "Profile"} />
                      <AvatarFallback className="bg-emerald-500/20 text-emerald-400">
                        {avatarInitials({ pseudonym: publicProfile?.username, name: publicProfile?.name, wallet: profileWallet })}
                      </AvatarFallback>
                    </Avatar>
                    <div>
                      <div className="font-semibold">Wallet Address</div>
                      <code className="text-sm text-muted-foreground font-mono">
                        {user.wallet_address}
                      </code>
                    </div>
                  </div>
                )}
                {balanceLoading ? (
                  <Skeleton className="h-8 w-32" />
                ) : balanceData && balanceData.balance != null ? (
                  <div className="flex items-baseline gap-2">
                    <span className="text-sm font-medium text-muted-foreground">USDC balance (Polygon):</span>
                    <span className="text-lg font-semibold font-mono tabular-nums">
                      {balanceData.balance.toLocaleString(undefined, {
                        minimumFractionDigits: 2,
                        maximumFractionDigits: 2,
                      })}{" "}
                      USDC
                    </span>
                  </div>
                ) : balanceData && balanceData.balance === null ? (
                  <div className="text-sm text-muted-foreground">USDC balance unavailable</div>
                ) : null}
                {userData && (
                  <div className="space-y-2">
                    {userData.email && (
                      <div>
                        <span className="text-sm font-medium text-muted-foreground">Email:</span>
                        <span className="ml-2">{userData.email}</span>
                      </div>
                    )}
                    {userData.username && (
                      <div>
                        <span className="text-sm font-medium text-muted-foreground">Username:</span>
                        <span className="ml-2">{userData.username}</span>
                      </div>
                    )}
                  </div>
                )}
              </div>
            )}
          </CardContent>
        </Card>

        <Card>
          <CardHeader>
            <CardTitle>Future Orders</CardTitle>
          </CardHeader>
          <CardContent>
            <FutureOrdersTable />
          </CardContent>
        </Card>
      </div>
    </div>
  );
}
