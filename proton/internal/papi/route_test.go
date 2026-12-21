package papi

import "testing"

func TestRouteTemplateKeepsOnlyTheRoutesWords(t *testing.T) {
	for path, want := range map[string]string{
		"/calendar/v1/user-settings":                       "/calendar/v1/user-settings",
		"/calendar/v1":                                     "/calendar/v1",
		"/calendar/v2/Q2FsZW5kYXI=/bootstrap":              "/calendar/v2/{id}/bootstrap",
		"/calendar/v1/cal-1/events/ev-2/attendees/att-3":   "/calendar/v1/{id}/events/{id}/attendees/{id}",
		"/calendar/v1/cal-1/events/ev-2/personal":          "/calendar/v1/{id}/events/{id}/personal",
		"/calendar/v1/cal-1/events/sync":                   "/calendar/v1/{id}/events/sync",
		"/calendar/v1/cal-1/modelevents/latest":            "/calendar/v1/{id}/modelevents/latest",
		"/calendar/v1/cal-1/modelevents/cursor-9":          "/calendar/v1/{id}/modelevents/{id}",
		"/core/v4/keys?Email=alice@example.com":            "/core/v4/keys",
		"/core/v4/keys/salts":                              "/core/v4/keys/salts",
		"/auth/v4/2fa":                                     "/auth/v4/2fa",
		"/mail/v4/messages/msg-1":                          "/mail/v4/messages/{id}",
		"/calendar/v1/cal-1/events?Start=1&Timezone=UTC#x": "/calendar/v1/{id}/events",
		// A route the helper does not know shows its words as {id} rather
		// than risk logging an address or an ID.
		"/calendar/v1/alice@example.com/busy-schedule": "/calendar/v1/{id}/{id}",
	} {
		if got := RouteTemplate(path); got != want {
			t.Errorf("RouteTemplate(%q) = %q, want %q", path, got, want)
		}
	}
}
