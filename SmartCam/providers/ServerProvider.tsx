import {
  createContext,
  useCallback,
  useContext,
  useEffect,
  useState,
  type ReactNode,
} from "react";
import { Platform } from "react-native";
import AsyncStorage from "@react-native-async-storage/async-storage";
import * as Notifications from "expo-notifications";
import Constants from "expo-constants";
import { normalizeServerHost, setServerHost } from "@/constants/api";

const STORAGE_IP_KEY = "@smartcam_server_ip";
const STORAGE_SERVER_ID_KEY = "@smartcam_server_id";

type ServerContextValue = {
  serverIp: string;
  serverId: string | null;
  isConfigured: boolean;
  apiUrl: string;
  wsUrl: string;
  updateServerIp: (
    newIp: string,
  ) => Promise<{ ok: boolean; ip: string; message: string }>;
  testServerConnection: (
    candidateIp: string,
  ) => Promise<{ ok: boolean; message: string; serverId?: string }>;
};

const ServerContext = createContext<ServerContextValue | undefined>(undefined);

async function getExpoPushTokenSafe(): Promise<string | null> {
  try {
    const { status: existingStatus } =
      await Notifications.getPermissionsAsync();
    let finalStatus = existingStatus;
    if (existingStatus !== "granted") {
      const { status } = await Notifications.requestPermissionsAsync();
      finalStatus = status;
    }
    if (finalStatus !== "granted") return null;

    const projectId =
      Constants.expoConfig?.extra?.eas?.projectId ??
      Constants.easConfig?.projectId;
    const tokenData = await Notifications.getExpoPushTokenAsync(
      projectId ? { projectId } : undefined,
    );
    return tokenData.data;
  } catch (e) {
    console.log("Failed to get Expo push token:", e);
    return null;
  }
}

async function registerTokenOnServer(host: string, token: string) {
  const controller = new AbortController();
  const timeoutId = setTimeout(() => controller.abort(), 4000);
  try {
    await fetch(`http://${host}:8000/push-tokens`, {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ token, platform: Platform.OS }),
      signal: controller.signal,
    });
  } catch (e) {
    console.log(`Failed to register push token on ${host}:`, e);
  } finally {
    clearTimeout(timeoutId);
  }
}

async function unregisterTokenFromServer(host: string, token: string) {
  const controller = new AbortController();
  const timeoutId = setTimeout(() => controller.abort(), 3000);
  try {
    await fetch(`http://${host}:8000/push-tokens`, {
      method: "DELETE",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ token }),
      signal: controller.signal,
    });
  } catch (e) {
    console.log(`Could not unregister push token from old server ${host}:`, e);
  } finally {
    clearTimeout(timeoutId);
  }
}

export function ServerProvider({ children }: { children: ReactNode }) {
  const [serverIp, setServerIp] = useState<string>("");
  const [serverId, setServerId] = useState<string | null>(null);
  const [isReady, setIsReady] = useState<boolean>(false);

  useEffect(() => {
    Promise.all([
      AsyncStorage.getItem(STORAGE_IP_KEY),
      AsyncStorage.getItem(STORAGE_SERVER_ID_KEY),
    ])
      .then(async ([savedIp, savedServerId]) => {
        if (savedIp) {
          const applied = setServerHost(savedIp);
          setServerIp(applied);
          setServerId(savedServerId);

          const token = await getExpoPushTokenSafe();
          if (token) {
            await registerTokenOnServer(applied, token);
          }
        }
      })
      .catch((e) => console.log("Failed to load server config:", e))
      .finally(() => setIsReady(true));
  }, []);

  const testServerConnection = useCallback(
    async (
      candidateIp: string,
    ): Promise<{ ok: boolean; message: string; serverId?: string }> => {
      const trimmed = candidateIp.trim();
      if (!trimmed) {
        return { ok: false, message: "Enter server IP address" };
      }

      const host = normalizeServerHost(trimmed);
      const controller = new AbortController();
      const timeoutId = setTimeout(() => controller.abort(), 3500);

      try {
        const response = await fetch(`http://${host}:8000/health`, {
          method: "GET",
          signal: controller.signal,
        });

        if (response.ok) {
          const data = await response.json();
          return {
            ok: true,
            message: `Connected to server (${host}:8000)`,
            serverId: data.server_id,
          };
        }
        return {
          ok: false,
          message: `Server returned HTTP ${response.status}`,
        };
      } catch (error) {
        const isTimeout =
          error instanceof Error && error.name === "AbortError";
        return {
          ok: false,
          message: isTimeout
            ? `Connection timed out (${host}:8000)`
            : `Cannot reach ${host}:8000 (check Wi-Fi or Tailscale)`,
        };
      } finally {
        clearTimeout(timeoutId);
      }
    },
    [],
  );

  const updateServerIp = useCallback(
    async (
      newIp: string,
    ): Promise<{ ok: boolean; ip: string; message: string }> => {
      const check = await testServerConnection(newIp);
      if (!check.ok) {
        return { ok: false, ip: newIp, message: check.message };
      }
      if (!check.serverId) {
        return { ok: false, ip: newIp, message: "Target is not a valid SmartCam server" };
      }

      const applied = setServerHost(newIp);
      const token = await getExpoPushTokenSafe();

      if (serverIp && serverIp !== applied && token) {
        await unregisterTokenFromServer(serverIp, token);
      }

      await AsyncStorage.setItem(STORAGE_IP_KEY, applied);
      await AsyncStorage.setItem(STORAGE_SERVER_ID_KEY, check.serverId);

      if (serverId && serverId !== check.serverId) {
        await AsyncStorage.removeItem("@alerts_cache_v2");
      }

      setServerIp(applied);
      setServerId(check.serverId);

      if (token) {
        await registerTokenOnServer(applied, token);
      }

      return {
        ok: true,
        ip: applied,
        message: `Connected and saved (${applied})`,
      };
    },
    [serverIp, serverId, testServerConnection],
  );

  if (!isReady) {
    return null;
  }

  return (
    <ServerContext.Provider
      value={{
        serverIp,
        serverId,
        isConfigured: Boolean(serverIp),
        apiUrl: serverIp ? `http://${serverIp}:8000` : "",
        wsUrl: serverIp ? `ws://${serverIp}:8000` : "",
        updateServerIp,
        testServerConnection,
      }}
    >
      {children}
    </ServerContext.Provider>
  );
}

export function useServer() {
  const context = useContext(ServerContext);
  if (!context) {
    throw new Error("useServer must be used within ServerProvider.");
  }
  return context;
}
