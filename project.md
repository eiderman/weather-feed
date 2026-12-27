# Goal

Create a script that aggregates weather information from several locations. When complete, we will have a script run every 15 minutes to get the latest information and update a static file.  Several clients will read the static file in order to display the weather.

## Location

Old Blewett Pass

* Elevation 4290ft
* Location 47°20'53"N 120°40'24"W

## Notes

* In the mountains, so elevation and local topography have a major impact.
* On the border of 2 NWS zones and so very important weather alerts occassionally aren't displayed.  Zones WAZ523 and WAZ048
* Most accurate estimate of snow fall has been Zone forecasts and we snow level of 4500-5000 is often more indicitive of our actual snow expectations. 
* We want Aurora forecast as well and especially want to generate synthetic alerts for unique opportunities (high numbers at that latitude, clear skies)
* It would be nice to know about other astronomical events (such as meteor showers) that are visible.
* Not close to any towns, so we want to use something like Open meteo with elevation override to get forecasts.
* Near a Snotel (Blewett Snotel) so this can be used for snow depth/aggregate percipitation. 
* CWOP station GW3895 (cwop) G3895 (madis) (not currently reporting) nearby for wind numbers/most accurate current temperature.
* High elevation and the UV impact means that on hot days, the feels like temperature is much higher than actual.

## We will have separate modules

* NWS (weatherstation_nws)
* snotel (snotel)
* cwop lookup (if we can't do it via nws)
* aurora/astronomical lookups (not implemented yet)
* open mateo

## Plan 
We will have a relatively simple script running on a raspberry pi that accumulates all the output, creates a simple file and pushes it to a pubic github.

Then we can have very thin clients (including a static webpage) that read the most recent file and use that to display the weather. We want the file to be spread across multiple lines and in a static order so that diffs are not onerous. 
