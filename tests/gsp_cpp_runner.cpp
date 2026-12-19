#include "gsp_protocol.h"
#include "third_party/picosha2.h"
#include <iostream>
#include <sstream>
int main ()
{
    movesense_gsp::Decoder decoder;
    std::array<uint64_t,2> samples {}, batches {};
    std::string line;
    while (std::getline (std::cin,line))
    {
        std::istringstream input (line); std::string kind; input >> kind;
        try
        {
            if (kind == "profile")
            {
                unsigned reference, preset, count; input >> reference >> preset >> count;
                decoder.profile (reference,preset,count); std::cout << "OK\n";
            }
            else if (kind == "data")
            {
                uint64_t mono, utc; uint32_t generation; std::string hex;
                input >> mono >> utc >> generation >> hex;
                movesense_gsp::Batch batch;
                if (!decoder.feed (movesense_gsp::unhex (hex),mono,utc,generation,batch)) std::cout << "PENDING\n";
                else
                {
                    batch.index = samples[batch.preset]; batch.batch_index = batches[batch.preset]++;
                    samples[batch.preset] += batch.count;
                    auto fingerprint = movesense_gsp::fingerprint (batch);
                    std::cout << "BATCH " << picosha2::hash256_hex_string (fingerprint) << " "
                        << movesense_gsp::hex (movesense_gsp::encode (batch)) << "\n";
                }
            }
            else throw std::runtime_error ("Unknown command");
        }
        catch (const std::exception &) { std::cout << "ERROR\n"; }
    }
}
