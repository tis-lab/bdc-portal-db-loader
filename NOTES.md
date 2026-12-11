This file lists the overall goals of this repository

- Create a CLI that allows running a few commands
- The commands should have similar options were possible.
- The commands will interact with a PostgreSQL database at a host, port, user, and password, and should be configurable.
- The default values of options should be looked up from the environment then a hard coded default, if the option is not specified. Use reasonable defaults.
- The commands read JSON files from data/release.  The direct subfolders are release names and each release folder might have one or more studies named by the folder name. Each study has a "harmonized" folder that contains the JSON files.
- Each JSON file name might have a prefix followed by the class name from the LinkML schema at schema/bdchm.yaml.
- Each command will load a JSON file of a specific class into PG.  Name the commands as load-X, one for each available JSON file.
- Ignore the .tsv files.
- Create a db-bootstrap, db-clean, and db-setup command to set up the databases and schemas. The SQL for the setup is under db/sql/setup.
- Each load command will process the JSON file into one or more PG tables.
- The load commands, by default, will load all the studies under a release folder.
- Participant load command should do the following:
  - Read the participant JSON files and insert them into the participant table. Take the releases name and study name from the folder names as described above.
  - The ordinal value is a generated sequence starting with 1 and that spans all the studies.
  - Use "N/A" if value is required but not present in the JSON.

- PG default to localhost and port 5431
- For now, just focus on database setup and loading participants
- use postgres user name and postgres password for now for admin access when needed. Otherwise, use the proper roles based on the database schemas.
- Whey you run tests, you can drop and recreate databases as needed on my local PG instance. No need to use a container. Also, once tests are done, leave the database as is and don't drop anything so I can see the results. Drop everything when tests are ran again as needed.
- The CLI will most likely be ran in a Windows environment.
- The logic for the CLI commands will also need to run in Azure functions in some pipeline so structure the code so it can be used that way as well in addition to the CLI use case. 
- Use PG 16
- Do not do any data validation but it will be helpful to log any failing records.  Process the recoreds in batches but when a batch fails iterate through the batch to find the failing records and log them to a log file. Create a log directory that is organized based on the schema and keep logs of previous runs. Each run has its own top folder.
- If a load command is reran, drop all the records that belong to the release and studies being loaded before reloading the studies.
- The ordinal values do not have to be persistent from one load to another.

- Ask any questions before proceeding.

Clarifications
- Do the bootstrapping in python instead of relying on psql.
- The db- commands are as you described.
- db-clean force drops everything that can be dropped. Don't fail if a drop fails due to some permissions.
- db-setup should not fail if objects already exist. use IF NOT...
- For dev purpose you can set the passwords of the needed roles to the same password being used to connect as postgres.
- load the attributes table as well when loading participants. the ordinal should match so you need to join by participant id to lookup the correct ordinal.
- Yes, create and drop partitions as needed. Loading a release should drop the same release if it already exists before recreating it.
- For now, the loading of a release is atomic and any existing partitions for that release should be dropped first.
- The --release option is needed if there is more than one.
- BDC_ prefix for environment variables that are not standardized.
- Create the "not implemented" command stubs but for now we're only loading from participant JSON.  I will ask about the others later.
- Use the library layout you suggested to facilitate reuse in Azure functions


- Demographics are missing so far but still create the minimal rows in the attributes table. Nulls or some default for anything missing but required.
- The load participant command should drop the full release first (all tables, with the retire function) and then create the participant tables. The later commands will just add to the release as needed.  Does this cover all the cases?
- Failing records do not role back the whole load command. load what can be loaded and log failing records.
- load all studies by default for now.  A release can only be loaded once (per class).  Does this make sense?
- We'll deal with the catalog schema later.
- The ordinal order you described is fine if there is no consent group.
