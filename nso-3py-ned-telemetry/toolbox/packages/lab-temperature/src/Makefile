all: ../load-dir/lab-temperature.fxs

../load-dir/lab-temperature.fxs: yang/lab-temperature.yang
	mkdir -p ../load-dir
	$(NCS_DIR)/bin/ncsc -c -o $@ $<
