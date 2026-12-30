# Follow records and the Jellyfin user library

Anifin follows are application state stored in `cfg["follow"]`. The follow page reads this application list. Jellyfin Favorite state is independent: favorite or unfavorite requests do not create, update, or remove Anifin follows.

The three user-library directories are a projection of the application follow set. Starting a follow updates the app record and refreshes the user-library projection; removing a follow removes the app record and refreshes the projection so the work disappears. Downloaded media and STRM content remain managed by the existing user-library projection and download flow.

Compatibility helpers for old Jellyfin favorite synchronization calls return without sending Favorite requests or changing follow records. Jellyfin proxy requests pass through normally.
