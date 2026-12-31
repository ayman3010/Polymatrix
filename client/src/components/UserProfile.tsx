import { useState, useEffect } from "react";
import { useQuery } from "@tanstack/react-query";
import { avatarInitials } from "@/lib/avatar";
import { Bell, ChevronDown, LogOut, User, Settings, UserCircle, Bot } from "lucide-react";
import { Avatar, AvatarFallback, AvatarImage } from "@/components/ui/avatar";
import {
  DropdownMenu,
  DropdownMenuContent,
  DropdownMenuItem,
  DropdownMenuLabel,
  DropdownMenuSeparator,
  DropdownMenuTrigger,
} from "@/components/ui/dropdown-menu";
import { Button } from "@/components/ui/button";
import apiClient from "@/lib/apiClient";

interface UserProfileProps {
  walletAddress: string;
  onLogout: () => void;
}

export default function UserProfile({ walletAddress, onLogout }: UserProfileProps) {
  const [hasNotifications, setHasNotifications] = useState(false);

  const { data: traderData } = useQuery({
    queryKey: ["publicProfile", walletAddress],
    queryFn: () => apiClient.getPublicProfile(walletAddress),
    enabled: !!walletAddress,
    staleTime: 5 * 60 * 1000,
    retry: false,
  });

  const userAvatar = traderData?.avatar;
  const polymarketName = traderData?.name || traderData?.username;
  const displayName = polymarketName || walletAddress?.slice(0, 6) + "..." + walletAddress?.slice(-4);

  const getInitials = (_name: string) =>
    avatarInitials({ pseudonym: traderData?.username, name: traderData?.name, wallet: walletAddress });

  return (
    <div className="flex items-center gap-3">
      {/* Notification Bell */}
      <Button
        variant="ghost"
        size="icon"
        className="relative h-9 w-9"
        onClick={() => {
          // TODO: Implement notifications
          setHasNotifications(false);
        }}
      >
        <Bell className="h-5 w-5" />
        {hasNotifications && (
          <span className="absolute top-1 right-1 h-2 w-2 bg-blue-600 rounded-full border-2 border-background" />
        )}
      </Button>

      {/* Separator */}
      <div className="h-6 w-px bg-border" />

      {/* User Profile Dropdown */}
      <DropdownMenu>
        <DropdownMenuTrigger asChild>
          <Button
            variant="ghost"
            className="flex items-center gap-2 h-auto p-1 hover:bg-transparent"
          >
            <Avatar className="h-9 w-9">
              <AvatarImage src={userAvatar} alt={displayName} />
              <AvatarFallback className="text-xs">
                {getInitials(displayName)}
              </AvatarFallback>
            </Avatar>
            <ChevronDown className="h-4 w-4 text-muted-foreground" />
          </Button>
        </DropdownMenuTrigger>
        <DropdownMenuContent align="end" className="w-56">
          <DropdownMenuLabel>
            <div className="flex flex-col space-y-1">
              <p className="text-sm font-medium leading-none">{displayName}</p>
              <p className="text-xs leading-none text-muted-foreground">
                {walletAddress?.slice(0, 6)}...{walletAddress?.slice(-4)}
              </p>
            </div>
          </DropdownMenuLabel>
          <DropdownMenuSeparator />
          <DropdownMenuItem onClick={() => window.location.href = '/me'}>
            <UserCircle className="mr-2 h-4 w-4" />
            <span>My Account</span>
          </DropdownMenuItem>
          <DropdownMenuItem onClick={() => window.location.href = '/bots'}>
            <Bot className="mr-2 h-4 w-4" />
            <span>My Bots</span>
          </DropdownMenuItem>
          <DropdownMenuItem onClick={() => window.location.href = `/trader/${walletAddress}`}>
            <User className="mr-2 h-4 w-4" />
            <span>My Trader Profile</span>
          </DropdownMenuItem>
          <DropdownMenuItem onClick={() => window.location.href = '/settings'}>
            <Settings className="mr-2 h-4 w-4" />
            <span>Trading Settings</span>
          </DropdownMenuItem>
          <DropdownMenuSeparator />
          <DropdownMenuItem onClick={onLogout} className="text-destructive">
            <LogOut className="mr-2 h-4 w-4" />
            <span>Log Out</span>
          </DropdownMenuItem>
        </DropdownMenuContent>
      </DropdownMenu>
    </div>
  );
}
