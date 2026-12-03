import { useEffect } from "react";
import * as Notifications from "expo-notifications";
import { Stack } from "expo-router";
import { PushNotificationsProvider } from "../providers/PushNotificationsProvider";
import { ServerProvider } from "../providers/ServerProvider";

export default function RootLayout() {
  useEffect(() => {
    const subscription = Notifications.addNotificationReceivedListener((notification) => {
      const jsReceivedMs = Date.now();
      const rawOsDate = notification.date;
      // Android zwraca czas w ms, iOS w sekundach -> normalizacja do ms:
      const osReceivedMs =
        rawOsDate < 1e12 ? Math.round(rawOsDate * 1000) : Math.round(rawOsDate);

      const formatLocal = (ms: number) =>
        new Date(ms).toLocaleTimeString("pl-PL", {
          hour12: false,
          hour: "2-digit",
          minute: "2-digit",
          second: "2-digit",
          fractionalSecondDigits: 3,
        });

      console.log(
        `[PUSH_E2E] OS_arrival=${formatLocal(osReceivedMs)} (${osReceivedMs}) | ` +
          `JS_listener=${formatLocal(jsReceivedMs)} (${jsReceivedMs})`,
      );
    });

    return () => subscription.remove();
  }, []);

  return (
    <ServerProvider>
      <PushNotificationsProvider>
        <Stack screenOptions={{ headerShown: false }} />
      </PushNotificationsProvider>
    </ServerProvider>
  );
}