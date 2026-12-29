# New Birdle

This is a Python/Django version of the original [Birdle](https://www.play-birdle.com), which was written in R/Shiny [here](https://github.com/mitchbeebe/birdle). 

The new game features several improvements:

- 🛜 Improved system uptime (no more grey screen!)
- 🐦 More birds (10k+)
- 🌎 Region selection that limits the daily bird, autocomplete suggestions, stats, and copied results to the selected region (this also means up to 8 daily games!)
- 📸 Multiple photos (often male/female/juvenile, but really whatever photos/labels are available on eBird)
- 🗺️ Map of recent eBird sightings, zoomed to the region you're playing or the bird's range
- 📊 Better stats page
- 📚 Practice page to improve your bird recognition

Future features may include account creation, leaderboards, practice stats, additional media on the bird of the day such as bird calls, and more.

![](early_demo.gif)

## Running it locally

You need [uv](https://docs.astral.sh/uv/) and Postgres, with a database called `birdle` and a user `postgres` whose password is `admin`.

1. Create a file called `.env` in the project folder:

   ```
   DJANGO_SECRET_KEY=any-random-text

   # Only needed to update the bird data
   EBIRD_API_KEY=your-ebird-key
   GBIF_USER=your-gbif-username
   GBIF_PASSWORD=your-gbif-password
   ```

   `DJANGO_SECRET_KEY` is private to your copy of the app. The [eBird key](https://ebird.org/api/keygen) and [GBIF account](https://www.gbif.org/) are free, and are sent to those services.

2. Create the tables, then load the birds, sightings and region lists:

   ```
   uv run python manage.py migrate
   uv run python manage.py import_regions
   uv run python manage.py sync_taxonomy
   uv run python manage.py load_sightings      # about 10 minutes
   uv run python manage.py update_birdregions  # can be slow, eBird limits requests
   ```

3. Add photos. The daily bird must have at least two, and a new database has none. Run `uv run python manage.py createsuperuser`, then add two images for a bird in the World region at `http://localhost:8001/admin/`.

4. Start the app with `uv run python manage.py runserver 8001` and open `http://localhost:8001/`.
