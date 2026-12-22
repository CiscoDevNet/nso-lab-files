all: ../load-dir/lab-vpn.fxs

../load-dir/lab-vpn.fxs: yang/lab-vpn.yang
	mkdir -p ../load-dir
	$(NCS_DIR)/bin/ncsc -c -o $@ $<
